package dev.horizon.voice;

import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.sqlite.SQLiteDatabase;
import android.database.sqlite.SQLiteOpenHelper;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.Date;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** App-private chat history with FTS4 retrieval and bounded request context. */
public final class ChatMemoryStore extends SQLiteOpenHelper {
    private static final String DATABASE_NAME = "arc_memory.db";
    private static final int DATABASE_VERSION = 2;

    private static final long DEFAULT_IDLE_TIMEOUT_MS = 4L * 60L * 60L * 1000L;
    private static final int DEFAULT_SESSION_CHAR_LIMIT = 48000;
    private static final int MAX_CONTEXT_CHARS = 22000;
    private static final int MAX_RECENT_CONTEXT_CHARS = 9000;
    private static final int MAX_RECALLED_CONTEXT_CHARS = 7000;
    private static final int MAX_RECALLED_TURNS = 4;
    private static final int MAX_RECENT_UI_CHARS = 16000;
    // Route for transcript-only rows; no turn ever uses it, so recall never reads them.
    static final String LOCAL_ROUTE = "arc-local";
    // Role for model-history-only rows: recalled as Arc's reply, never shown in the transcript.
    static final String RECALL_ROLE = "recall";
    // An agent result whose content the final reply took over: kept, but no longer shown.
    static final String REPLACED_ROLE = "replaced";
    private static final String ON_SCREEN = "role NOT IN ('" + RECALL_ROLE + "', '" + REPLACED_ROLE + "')";
    private static final int MAX_SEARCH_TERMS = 10;
    private static final String IN_CHANNEL = "session_id IN (SELECT _id FROM sessions WHERE channel_id=?)";

    private static final Pattern WORD_PATTERN = Pattern.compile("[\\p{L}\\p{N}]{2,}");
    private static final Set<String> STOP_WORDS = new HashSet<>(Arrays.asList(
            "a", "about", "after", "all", "an", "and", "are", "as", "at", "be", "because",
            "before", "but", "by", "can", "could", "did", "do", "does", "for", "from", "had",
            "has", "have", "how", "i", "if", "in", "into", "is", "it", "me", "my", "of", "on",
            "or", "our", "please", "should", "so", "tell", "that", "the", "their", "them", "then",
            "there", "these", "they", "this", "to", "was", "we", "were", "what", "when", "where",
            "which", "who", "why", "will", "with", "would", "you", "your"));

    private static final String CHANNEL_COLUMN = "channel_id INTEGER NOT NULL DEFAULT " + ArcChannels.MAIN;

    private final int sessionCharLimit;
    private final long idleTimeoutMs;

    public ChatMemoryStore(Context context) {
        this(context, DATABASE_NAME, DEFAULT_SESSION_CHAR_LIMIT, DEFAULT_IDLE_TIMEOUT_MS);
    }

    public ChatMemoryStore(Context context, String databaseName, int sessionCharLimit, long idleTimeoutMs) {
        super(context.getApplicationContext(), databaseName, null, DATABASE_VERSION);
        this.sessionCharLimit = Math.max(1, sessionCharLimit);
        this.idleTimeoutMs = Math.max(1L, idleTimeoutMs);
    }

    @Override public void onCreate(SQLiteDatabase db) {
        db.execSQL("CREATE TABLE sessions ("
                + "_id INTEGER PRIMARY KEY AUTOINCREMENT,"
                + "route TEXT NOT NULL,"
                + "started_at INTEGER NOT NULL,"
                + "last_activity INTEGER NOT NULL,"
                + "char_count INTEGER NOT NULL DEFAULT 0,"
                + "previous_session_id INTEGER NOT NULL DEFAULT -1,"
                + CHANNEL_COLUMN + ")");
        db.execSQL("CREATE TABLE messages ("
                + "_id INTEGER PRIMARY KEY AUTOINCREMENT,"
                + "session_id INTEGER NOT NULL,"
                + "turn_id TEXT NOT NULL,"
                + "role TEXT NOT NULL,"
                + "route TEXT NOT NULL,"
                + "content TEXT NOT NULL,"
                + "created_at INTEGER NOT NULL)");
        db.execSQL("CREATE INDEX messages_session_order ON messages(session_id, _id)");
        db.execSQL("CREATE INDEX messages_turn ON messages(turn_id)");
        db.execSQL("CREATE INDEX sessions_route_activity ON sessions(route, last_activity)");
        db.execSQL("CREATE VIRTUAL TABLE messages_fts USING fts4(content, tokenize=unicode61)");
        addChannels(db);
    }

    @Override public void onUpgrade(SQLiteDatabase db, int oldVersion, int newVersion) {
        if (oldVersion >= 2) return;
        // The screen and the task service open the database separately, so both may try to upgrade it.
        boolean upgraded = false;
        try (Cursor columns = db.rawQuery("PRAGMA table_info(sessions)", null)) {
            while (columns.moveToNext()) upgraded |= "channel_id".equals(columns.getString(1));
        }
        if (upgraded) return;
        db.execSQL("ALTER TABLE sessions ADD COLUMN " + CHANNEL_COLUMN);
        addChannels(db);
    }

    /** Everything said before channels existed belongs to the main one, and has been read. */
    private static void addChannels(SQLiteDatabase db) {
        db.execSQL("CREATE TABLE channels ("
                + "_id INTEGER PRIMARY KEY AUTOINCREMENT,"
                + "name TEXT NOT NULL,"
                + "about TEXT NOT NULL,"
                + "icon TEXT NOT NULL,"
                + "read_up_to INTEGER NOT NULL DEFAULT 0)");
        db.execSQL("INSERT INTO channels(_id, name, about, icon, read_up_to) "
                + "VALUES (?, 'Everything', 'Your main channel', 'layers', (SELECT IFNULL(MAX(_id), 0) FROM messages))",
                new Object[]{ArcChannels.MAIN});
    }

    /** Every channel, oldest first, so the main one leads. A channel is unread while it holds a reply not yet shown. */
    List<ArcChannels.Channel> channels() {
        List<ArcChannels.Channel> channels = new ArrayList<>();
        try (Cursor cursor = getReadableDatabase().rawQuery("SELECT c._id, c.name, c.about, c.icon, EXISTS("
                + "SELECT 1 FROM messages m JOIN sessions s ON s._id=m.session_id "
                + "WHERE s.channel_id=c._id AND m._id>c.read_up_to AND m.role='assistant') "
                + "FROM channels c ORDER BY c._id", null)) {
            while (cursor.moveToNext()) {
                channels.add(new ArcChannels.Channel(cursor.getLong(0), cursor.getString(1), cursor.getString(2),
                        cursor.getString(3), cursor.getInt(4) != 0));
            }
        }
        return channels;
    }

    long addChannel(String name, String about, String icon) {
        return getWritableDatabase().insertOrThrow("channels", null, channelValues(name, about, icon));
    }

    void updateChannel(long id, String name, String about, String icon) {
        getWritableDatabase().update("channels", channelValues(name, about, icon), "_id=?", new String[]{Long.toString(id)});
    }

    private static ContentValues channelValues(String name, String about, String icon) {
        ContentValues values = new ContentValues();
        values.put("name", name);
        values.put("about", about);
        values.put("icon", icon);
        return values;
    }

    /** Deletes a channel with everything said in it. */
    synchronized void deleteChannel(long id) {
        SQLiteDatabase db = getWritableDatabase();
        String[] channel = {Long.toString(id)};
        db.beginTransaction();
        try {
            db.delete("messages_fts", "docid IN (SELECT _id FROM messages WHERE " + IN_CHANNEL + ")", channel);
            db.delete("messages", IN_CHANNEL, channel);
            db.delete("sessions", "channel_id=?", channel);
            db.delete("channels", "_id=?", channel);
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
    }

    /** The user has this channel on screen, so nothing in it is new any more. */
    synchronized void markRead(long id) {
        getWritableDatabase().execSQL("UPDATE channels SET read_up_to=(SELECT IFNULL(MAX(_id), 0) FROM messages) WHERE _id=? "
                + "AND read_up_to<(SELECT IFNULL(MAX(_id), 0) FROM messages WHERE " + IN_CHANNEL + ")", new Object[]{id, id});
    }

    public Turn beginTurn(String prompt, String route, long nowMillis) {
        return beginTurn(Collections.singletonList(prompt), route, nowMillis, UUID.randomUUID().toString(), ArcChannels.MAIN);
    }

    /** Starts a turn that answers one or more messages sent in a row; each keeps its own place in the transcript. */
    synchronized Turn beginTurn(List<String> messages, String route, long nowMillis, String turnId, long channel) {
        String prompt = messages.get(0) == null ? null : String.join("\n", messages);
        if (prompt == null || prompt.trim().isEmpty()) throw new IllegalArgumentException("Prompt is empty");
        String safeRoute = route == null || route.trim().isEmpty() ? "openrouter" : route.trim();
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            long sessionId = -1L;
            long previousSessionId = -1L;
            long lastActivity = 0L;
            int charCount = 0;
            Cursor cursor = db.rawQuery("SELECT _id, last_activity, char_count, previous_session_id "
                            + "FROM sessions WHERE route=? AND channel_id=? ORDER BY last_activity DESC, _id DESC LIMIT 1",
                    new String[]{safeRoute, Long.toString(channel)});
            try {
                if (cursor.moveToFirst()) {
                    sessionId = cursor.getLong(0);
                    lastActivity = cursor.getLong(1);
                    charCount = cursor.getInt(2);
                    previousSessionId = cursor.getLong(3);
                }
            } finally {
                cursor.close();
            }

            boolean newSession = sessionId < 0L;
            if (sessionId >= 0L) {
                long idleFor = Math.max(0L, nowMillis - lastActivity);
                if (idleFor >= idleTimeoutMs || charCount + prompt.length() > sessionCharLimit) {
                    previousSessionId = sessionId;
                    sessionId = -1L;
                    charCount = 0;
                    newSession = true;
                }
            }
            if (sessionId < 0L) sessionId = insertSession(db, safeRoute, nowMillis, previousSessionId, channel);

            for (String message : messages) insertMessage(db, sessionId, turnId, "user", safeRoute, message, nowMillis);
            ContentValues update = new ContentValues();
            update.put("last_activity", nowMillis);
            update.put("char_count", charCount + prompt.length());
            db.update("sessions", update, "_id=?", new String[]{Long.toString(sessionId)});
            db.setTransactionSuccessful();
            return new Turn(sessionId, previousSessionId, turnId, safeRoute, newSession, channel);
        } finally {
            db.endTransaction();
        }
    }

    /** Adds messages the user sent while this turn was being worked on, which its reply will also answer. */
    synchronized void addMessages(Turn turn, List<String> messages, long nowMillis) {
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            for (String message : messages) {
                insertMessage(db, turn.sessionId, turn.turnId, "user", turn.route, message, nowMillis);
                db.execSQL("UPDATE sessions SET last_activity=?, char_count=char_count+? WHERE _id=?",
                        new Object[]{nowMillis, message.length(), turn.sessionId});
            }
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
    }

    /**
     * Saves the turn's final reply. {@code visible} is what the transcript shows, without results already shown;
     * {@code recall} is the reply as written, which is what model history keeps, exactly as before results were shown
     * early. When they differ, the visible copy is transcript-only and the recall copy is hidden from the transcript.
     */
    public synchronized void completeTurn(Turn turn, String visible, String recall, long nowMillis) {
        if (turn == null) return;
        boolean hasRecall = recall != null && !recall.trim().isEmpty();
        if (!hasRecall || recall.equals(visible)) {
            completeTurn(turn, hasRecall ? recall : visible, nowMillis);
            return;
        }
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            if (visible != null && !visible.trim().isEmpty()) {
                insertMessage(db, turn.sessionId, turn.turnId, "assistant", LOCAL_ROUTE, visible, nowMillis);
            }
            insertMessage(db, turn.sessionId, turn.turnId, RECALL_ROLE, turn.route, recall, nowMillis);
            db.execSQL("UPDATE sessions SET last_activity=?, char_count=char_count+? WHERE _id=?",
                    new Object[]{nowMillis, recall.length(), turn.sessionId});
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
    }

    public synchronized void completeTurn(Turn turn, String response, long nowMillis) {
        if (turn == null || response == null || response.trim().isEmpty()) return;
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            insertMessage(db, turn.sessionId, turn.turnId, "assistant", turn.route, response, nowMillis);
            db.execSQL("UPDATE sessions SET last_activity=?, char_count=char_count+? WHERE _id=?",
                    new Object[]{nowMillis, response.length(), turn.sessionId});
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
    }

    public synchronized ContextSnapshot buildContext(Turn turn, String prompt) {
        if (turn == null) throw new IllegalArgumentException("Turn is missing");
        SQLiteDatabase db = getReadableDatabase();
        int promptChars = prompt == null ? 0 : prompt.length();
        int remaining = Math.max(0, MAX_CONTEXT_CHARS - Math.min(promptChars, MAX_CONTEXT_CHARS) - 800);
        int recentBudget = Math.min(MAX_RECENT_CONTEXT_CHARS, remaining * 2 / 3);
        List<Message> recent = loadRecentMessages(db, turn.sessionId, turn.turnId, turn.route, recentBudget);
        int memoryBudget = Math.min(MAX_RECALLED_CONTEXT_CHARS,
                Math.max(0, remaining - measure(recent)));
        Set<String> recentTurnIds = new HashSet<>();
        for (Message message : recent) recentTurnIds.add(message.turnId);
        MemoryResult memory = searchOlderTurns(db, turn, prompt, recentTurnIds, memoryBudget);
        return new ContextSnapshot(recent, memory.text, memory.turnCount, turn.newSession);
    }

    private long insertSession(SQLiteDatabase db, String route, long nowMillis, long previousSessionId, long channel) {
        ContentValues values = new ContentValues();
        values.put("route", route);
        values.put("started_at", nowMillis);
        values.put("last_activity", nowMillis);
        values.put("char_count", 0);
        values.put("previous_session_id", previousSessionId);
        values.put("channel_id", channel);
        return db.insertOrThrow("sessions", null, values);
    }

    private static void insertMessage(SQLiteDatabase db, long sessionId, String turnId, String role,
                                      String route, String content, long nowMillis) {
        ContentValues values = new ContentValues();
        values.put("session_id", sessionId);
        values.put("turn_id", turnId);
        values.put("role", role);
        values.put("route", route);
        values.put("content", content);
        values.put("created_at", nowMillis);
        long messageId = db.insertOrThrow("messages", null, values);
        db.execSQL("INSERT INTO messages_fts(rowid, content) VALUES (?, ?)",
                new Object[]{messageId, content});
    }

    private List<Message> loadRecentMessages(SQLiteDatabase db, long sessionId, String excludedTurnId,
                                             String route, int maxChars) {
        if (maxChars <= 0) return Collections.emptyList();
        String sql = "SELECT turn_id, role, content, route, created_at FROM messages WHERE session_id=? AND route=?";
        List<String> args = new ArrayList<>();
        args.add(Long.toString(sessionId));
        args.add(route);
        if (excludedTurnId != null) {
            sql += " AND turn_id<>?";
            args.add(excludedTurnId);
        }
        sql += " ORDER BY _id DESC LIMIT 80";
        return readMessages(db, sql, args.toArray(new String[0]), maxChars);
    }

    /** One channel's on-device transcript, over all routes. Model retrieval still uses only its original route. */
    synchronized List<Message> getArcMessages(long channel) {
        String[] args = {Long.toString(channel)};
        SQLiteDatabase db = getReadableDatabase();
        // The latest turn is always shown in full: its final reply leaves out results already shown earlier in the
        // turn, so none of them may fall outside the transcript window. The budget applies only to older turns.
        String latestTurn = null;
        Cursor latest = db.rawQuery("SELECT turn_id FROM messages WHERE " + ON_SCREEN + " AND " + IN_CHANNEL
                + " ORDER BY _id DESC LIMIT 1", args);
        try {
            if (latest.moveToFirst()) latestTurn = latest.getString(0);
        } finally {
            latest.close();
        }
        return readMessages(db, "SELECT turn_id, role, content, route, created_at FROM messages WHERE " + ON_SCREEN + " AND "
                + IN_CHANNEL + " ORDER BY _id DESC LIMIT 80", args, MAX_RECENT_UI_CHARS, latestTurn);
    }

    /**
     * Saves an agent result to the transcript as soon as it arrives. It is shown on this device only: its route is
     * never a turn's route, so model recall, which always filters by route, never sends raw agent text to a model.
     * Follow-ups recall the turn's final reply instead, as before.
     */
    public synchronized void addLocalResult(Turn turn, String result, long nowMillis) {
        if (turn == null || result == null || result.trim().isEmpty()) return;
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            insertMessage(db, turn.sessionId, turn.turnId, "assistant", LOCAL_ROUTE, result, nowMillis);
            db.execSQL("UPDATE sessions SET last_activity=? WHERE _id=?", new Object[]{nowMillis, turn.sessionId});
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
    }

    /**
     * Saves a final reply that already says what the agents' results did, so the conversation shows one answer instead
     * of the same answer twice. The results stay in the database but leave the transcript. Both happen or neither.
     */
    synchronized void completeTurnReplacingResults(Turn turn, String visible, String recall, long nowMillis) {
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            ContentValues hidden = new ContentValues();
            hidden.put("role", REPLACED_ROLE);
            db.update("messages", hidden, "turn_id=? AND route=?", new String[]{turn.turnId, LOCAL_ROUTE});
            completeTurn(turn, visible, recall, nowMillis);
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
    }

    private List<Message> readMessages(SQLiteDatabase db, String sql, String[] args, int maxChars) {
        return readMessages(db, sql, args, maxChars, null);
    }

    private List<Message> readMessages(SQLiteDatabase db, String sql, String[] args, int maxChars, String exemptTurn) {
        Cursor cursor = db.rawQuery(sql, args);
        List<Message> descending = new ArrayList<>();
        int remaining = maxChars;
        try {
            while (cursor.moveToNext()) {
                String content = cursor.getString(2);
                if (content == null) content = "";
                if (exemptTurn != null && exemptTurn.equals(cursor.getString(0))) {
                    descending.add(new Message(cursor.getString(1), content, cursor.getString(3), cursor.getString(0), cursor.getLong(4)));
                    continue;
                }
                if (remaining <= 0) break;
                String clipped = tail(content, remaining);
                // A labelled agent result that can't keep its label is omitted, and nothing older fits either.
                if (clipped.isEmpty() && !content.isEmpty()) break;
                descending.add(new Message(cursor.getString(1), clipped, cursor.getString(3), cursor.getString(0), cursor.getLong(4)));
                remaining -= clipped.length();
            }
        } finally {
            cursor.close();
        }
        Collections.reverse(descending);
        return descending;
    }

    private MemoryResult searchOlderTurns(SQLiteDatabase db, Turn turn, String prompt,
                                          Set<String> recentTurnIds, int maxChars) {
        if (maxChars <= 0) return new MemoryResult("", 0);
        String matchQuery = buildFtsQuery(prompt);
        Map<String, Hit> hits = new HashMap<>();
        if (!matchQuery.isEmpty()) {
            Cursor cursor = db.rawQuery("SELECT m.turn_id, m.created_at, matchinfo(messages_fts, 'pcx') "
                            + "FROM messages_fts JOIN messages m ON m._id=messages_fts.rowid "
                            + "WHERE messages_fts MATCH ? AND m.route=? AND m.turn_id<>?"
                            // The main channel remembers every channel; the others keep to their own subject.
                            + (turn.channel == ArcChannels.MAIN ? "" : " AND m." + IN_CHANNEL),
                    turn.channel == ArcChannels.MAIN ? new String[]{matchQuery, turn.route, turn.turnId}
                            : new String[]{matchQuery, turn.route, turn.turnId, Long.toString(turn.channel)});
            try {
                while (cursor.moveToNext()) {
                    String turnId = cursor.getString(0);
                    if (recentTurnIds.contains(turnId)) continue;
                    long createdAt = cursor.getLong(1);
                    double score = scoreMatchInfo(cursor.getBlob(2), createdAt);
                    Hit existing = hits.get(turnId);
                    if (existing == null) hits.put(turnId, new Hit(turnId, createdAt, score));
                    else {
                        existing.score = Math.max(existing.score, score);
                        existing.createdAt = Math.max(existing.createdAt, createdAt);
                    }
                }
            } finally {
                cursor.close();
            }
        }

        List<Hit> ranked = new ArrayList<>(hits.values());
        Collections.sort(ranked, (left, right) -> Double.compare(right.score, left.score));
        StringBuilder recalled = new StringBuilder();
        int count = 0;
        for (Hit hit : ranked) {
            if (count >= MAX_RECALLED_TURNS || recalled.length() >= maxChars) break;
            List<Message> messages = loadTurn(db, hit.turnId, turn.route);
            if (appendTurn(recalled, messages, hit.createdAt, maxChars)) count++;
        }

        if (count == 0 && turn.previousSessionId >= 0L && recalled.length() < maxChars) {
            List<String> priorTurnIds = loadLatestTurnIds(db, turn.previousSessionId, turn.route, 2);
            Collections.reverse(priorTurnIds);
            for (String priorTurnId : priorTurnIds) {
                List<Message> messages = loadTurn(db, priorTurnId, turn.route);
                long createdAt = messages.isEmpty() ? 0L : messages.get(messages.size() - 1).createdAt;
                if (appendTurn(recalled, messages, createdAt, maxChars)) count++;
            }
        }
        return new MemoryResult(recalled.toString(), count);
    }

    private static String buildFtsQuery(String prompt) {
        if (prompt == null || prompt.isEmpty()) return "";
        Matcher matcher = WORD_PATTERN.matcher(prompt.toLowerCase(Locale.ROOT));
        LinkedHashSet<String> terms = new LinkedHashSet<>();
        while (matcher.find() && terms.size() < MAX_SEARCH_TERMS) {
            String word = matcher.group();
            if (!STOP_WORDS.contains(word)) terms.add(word);
        }
        if (terms.isEmpty()) return "";
        StringBuilder query = new StringBuilder();
        for (String term : terms) {
            if (query.length() > 0) query.append(" OR ");
            query.append('"').append(term).append('"');
        }
        return query.toString();
    }

    private static double scoreMatchInfo(byte[] blob, long createdAt) {
        if (blob == null || blob.length < 12) return 0.0;
        ByteBuffer values = ByteBuffer.wrap(blob).order(ByteOrder.nativeOrder());
        int phrases = values.getInt();
        int columns = values.getInt();
        int documentCount = values.getInt();
        if (phrases < 0 || columns <= 0 || documentCount <= 0) return 0.0;
        double score = 0.0;
        for (int phrase = 0; phrase < phrases; phrase++) {
            for (int column = 0; column < columns; column++) {
                if (values.remaining() < 12) return score;
                int hitsInRow = values.getInt();
                values.getInt();
                int documentsWithPhrase = values.getInt();
                if (hitsInRow > 0) {
                    double rarity = Math.log(1.0 + documentCount / (1.0 + documentsWithPhrase));
                    score += (1.0 + Math.log(hitsInRow)) * rarity;
                }
            }
        }
        long age = Math.max(0L, System.currentTimeMillis() - createdAt);
        double recency = 1.0 / (1.0 + age / (30.0 * 24.0 * 60.0 * 60.0 * 1000.0));
        return score * (0.75 + 0.25 * recency);
    }

    private List<Message> loadTurn(SQLiteDatabase db, String turnId, String route) {
        Cursor cursor = db.rawQuery("SELECT role, content, created_at FROM messages "
                        + "WHERE turn_id=? AND route=? ORDER BY _id ASC",
                new String[]{turnId, route});
        List<Message> messages = new ArrayList<>();
        try {
            while (cursor.moveToNext()) {
                messages.add(new Message(cursor.getString(0), cursor.getString(1), route, turnId,
                        cursor.getLong(2)));
            }
        } finally {
            cursor.close();
        }
        return messages;
    }

    private List<String> loadLatestTurnIds(SQLiteDatabase db, long sessionId, String route, int limit) {
        Cursor cursor = db.rawQuery("SELECT turn_id, MAX(_id) AS last_message FROM messages "
                        + "WHERE session_id=? AND route=? GROUP BY turn_id ORDER BY last_message DESC LIMIT ?",
                new String[]{Long.toString(sessionId), route, Integer.toString(limit)});
        List<String> ids = new ArrayList<>();
        try {
            while (cursor.moveToNext()) ids.add(cursor.getString(0));
        } finally {
            cursor.close();
        }
        return ids;
    }

    private static boolean appendTurn(StringBuilder output, List<Message> messages, long createdAt, int maxChars) {
        if (messages.isEmpty() || output.length() >= maxChars) return false;
        StringBuilder turn = new StringBuilder();
        turn.append("[Earlier exchange, ").append(formatDate(createdAt)).append("]\n");
        for (Message message : messages) {
            turn.append("user".equals(message.role) ? "User: " : "Arc: ")
                    .append(clip(message.content, 1200)).append('\n');
        }
        turn.append('\n');
        int remaining = maxChars - output.length();
        if (turn.length() > remaining) {
            if (remaining < 80) return false;
            output.append(turn.substring(0, remaining));
            return true;
        }
        output.append(turn);
        return true;
    }

    private static String formatDate(long millis) {
        return new SimpleDateFormat("yyyy-MM-dd HH:mm", Locale.getDefault()).format(new Date(millis));
    }

    private static String clip(String text, int maxChars) {
        return ArcDelivery.clipKeepingLabel(text, maxChars, "…");
    }

    private static String tail(String text, int maxChars) {
        return ArcDelivery.clipKeepingLabel(text, maxChars, "");
    }

    private static int measure(List<Message> messages) {
        int length = 0;
        for (Message message : messages) length += message.content.length();
        return length;
    }

    private static final class Hit {
        final String turnId;
        long createdAt;
        double score;

        Hit(String turnId, long createdAt, double score) {
            this.turnId = turnId;
            this.createdAt = createdAt;
            this.score = score;
        }
    }

    private static final class MemoryResult {
        final String text;
        final int turnCount;

        MemoryResult(String text, int turnCount) {
            this.text = text;
            this.turnCount = turnCount;
        }
    }

    public static final class Message {
        private final String role;
        private final String content;
        private final String route;
        private final String turnId;
        private final long createdAt;

        Message(String role, String content, String route, String turnId) {
            this(role, content, route, turnId, 0L);
        }

        Message(String role, String content, String route, String turnId, long createdAt) {
            this.role = role;
            this.content = content;
            this.route = route;
            this.turnId = turnId;
            this.createdAt = createdAt;
        }

        public String getRole() { return role; }
        public String getContent() { return content; }
        public String getTurnId() { return turnId; }
        long getCreatedAt() { return createdAt; }
    }

    public static final class Turn {
        private final long sessionId;
        private final long previousSessionId;
        private final String turnId;
        private final String route;
        private final boolean newSession;
        private final long channel;

        Turn(long sessionId, long previousSessionId, String turnId, String route, boolean newSession, long channel) {
            this.sessionId = sessionId;
            this.previousSessionId = previousSessionId;
            this.turnId = turnId;
            this.route = route;
            this.newSession = newSession;
            this.channel = channel;
        }

        public long getSessionId() { return sessionId; }
        public String getTurnId() { return turnId; }
    }

    public static final class ContextSnapshot {
        private final List<Message> recentMessages;
        private final String recalledText;
        private final int recalledTurnCount;
        private final boolean newSession;

        ContextSnapshot(List<Message> recentMessages, String recalledText, int recalledTurnCount,
                        boolean newSession) {
            this.recentMessages = Collections.unmodifiableList(new ArrayList<>(recentMessages));
            this.recalledText = recalledText;
            this.recalledTurnCount = recalledTurnCount;
            this.newSession = newSession;
        }

        public List<Message> getRecentMessages() { return recentMessages; }
        public String getRecalledText() { return recalledText; }

    }
}
