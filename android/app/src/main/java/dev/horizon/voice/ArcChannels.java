package dev.horizon.voice;

import android.content.Context;
import android.content.SharedPreferences;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Conversations that each keep to one subject, beside a main one that remembers them all. Every change here also
 * updates the screen, whoever makes it. Problems are thrown as sentences Arc can say as they are.
 */
final class ArcChannels {
    /** The channel Arc starts with. It can't be renamed or deleted. */
    static final long MAIN = 1;
    static final int MAX_NAME = 40, MAX_ABOUT = 200;
    private static final String OPEN = "open_channel";

    static final class Channel {
        final long id;
        final String name, about, icon;
        /** Whether it holds a reply the user hasn't seen. */
        final boolean unread;

        Channel(long id, String name, String about, String icon, boolean unread) {
            this.id = id;
            this.name = name;
            this.about = about;
            this.icon = icon;
            this.unread = unread;
        }
    }

    /** Icons a channel can have, by name. The first is used when none is chosen. */
    static final Map<String, Integer> ICONS = new LinkedHashMap<>();
    static {
        ICONS.put("chat", R.drawable.ic_channel_chat);
        ICONS.put("tasks", R.drawable.ic_channel_tasks);
        ICONS.put("book", R.drawable.ic_channel_book);
        ICONS.put("work", R.drawable.ic_channel_work);
        ICONS.put("code", R.drawable.ic_channel_code);
        ICONS.put("tools", R.drawable.ic_channel_tools);
        ICONS.put("car", R.drawable.ic_channel_car);
        ICONS.put("home", R.drawable.ic_channel_home);
        ICONS.put("shopping", R.drawable.ic_channel_shopping);
        ICONS.put("health", R.drawable.ic_channel_health);
        ICONS.put("travel", R.drawable.ic_channel_travel);
        ICONS.put("star", R.drawable.ic_channel_star);
    }

    private static final int[] COLORS = {0xff78aef5, 0xffee82ae, 0xffa595f7, 0xff66cdb5, 0xffecb55c, 0xff8fce72};

    private ArcChannels() { }

    static int icon(Channel channel) {
        return channel.id == MAIN ? R.drawable.ic_channel_all : ICONS.getOrDefault(channel.icon, R.drawable.ic_channel_chat);
    }

    static int color(Channel channel) {
        return channel.id == MAIN ? 0xffff886f : COLORS[(int) (channel.id % COLORS.length)];
    }

    /** Every channel, the main one first. */
    static List<Channel> all(Context context) {
        try (ChatMemoryStore memory = new ChatMemoryStore(context)) { return memory.channels(); }
    }

    /** The channel on screen. */
    static Channel current(Context context) {
        List<Channel> channels = all(context);
        Channel open = byId(channels, currentId(context));
        return open == null ? channels.get(0) : open;
    }

    static long currentId(Context context) { return settings(context).getLong(OPEN, MAIN); }

    /** Finds a channel by its spoken or typed name, ignoring case, spaces and punctuation. Null if there is none. */
    static Channel find(Context context, String name) {
        for (Channel channel : all(context)) if (key(channel.name).equals(key(name))) return channel;
        return null;
    }

    /** @param about what the channel is for, or empty; @param icon one of {@link #ICONS}, or empty */
    static Channel create(Context context, String name, String about, String icon) {
        String cleaned = checkedName(context, name, 0);
        String purpose = checkedAbout(about);
        long id;
        try (ChatMemoryStore memory = new ChatMemoryStore(context)) { id = memory.addChannel(cleaned, purpose, checkedIcon(icon)); }
        ArcTaskService.changed(context);
        return byId(all(context), id);
    }

    /** Changes what isn't null. */
    static void update(Context context, long id, String name, String about, String icon) {
        Channel channel = existing(context, id, "renamed");
        String newName = name == null ? channel.name : checkedName(context, name, id);
        String newAbout = about == null ? channel.about : checkedAbout(about);
        String newIcon = icon == null ? channel.icon : checkedIcon(icon);
        try (ChatMemoryStore memory = new ChatMemoryStore(context)) { memory.updateChannel(id, newName, newAbout, newIcon); }
        ArcTaskService.changed(context);
    }

    /** Deletes the channel and everything said in it, for good. */
    static void delete(Context context, long id) {
        Channel channel = existing(context, id, "deleted");
        if (!ArcTaskService.pending(id).isEmpty()) {
            throw new IllegalArgumentException("I'm still working on something in " + channel.name + ". Try again when I'm done there.");
        }
        try (ChatMemoryStore memory = new ChatMemoryStore(context)) { memory.deleteChannel(id); }
        if (currentId(context) == id) settings(context).edit().putLong(OPEN, MAIN).apply();
        ArcTaskService.changed(context);
    }

    /** Puts a channel on screen. New messages then go there. */
    static void open(Context context, long id) {
        if (byId(all(context), id) == null) throw new IllegalArgumentException("That channel doesn't exist any more.");
        settings(context).edit().putLong(OPEN, id).apply();
        ArcTaskService.changed(context);
    }

    /** What to tell the model about the channel it is answering in. The main one has no subject of its own. */
    static String focus(Context context, long id) {
        Channel channel = id == MAIN ? null : byId(all(context), id);
        return channel == null ? "" : "This conversation is the user's \"" + channel.name + "\" channel"
                + (channel.about.isEmpty() ? "" : ", about: " + channel.about) + ". Read short or vague messages with that subject in mind.\n";
    }

    static Channel byId(List<Channel> channels, long id) {
        for (Channel channel : channels) if (channel.id == id) return channel;
        return null;
    }

    private static Channel existing(Context context, long id, String change) {
        if (id == MAIN) throw new IllegalArgumentException("The main channel can't be " + change + ".");
        Channel channel = byId(all(context), id);
        if (channel == null) throw new IllegalArgumentException("That channel doesn't exist any more.");
        return channel;
    }

    private static String checkedName(Context context, String name, long id) {
        String cleaned = tidy(name);
        if (key(cleaned).isEmpty()) throw new IllegalArgumentException("Give the channel a name.");
        if (cleaned.length() > MAX_NAME) throw new IllegalArgumentException("Keep the name under " + MAX_NAME + " characters.");
        Channel taken = find(context, cleaned);
        if (taken != null && taken.id != id) throw new IllegalArgumentException("There's already a channel called " + taken.name + ".");
        return cleaned;
    }

    private static String checkedAbout(String about) {
        String cleaned = tidy(about);
        if (cleaned.length() > MAX_ABOUT) throw new IllegalArgumentException("Keep the description under " + MAX_ABOUT + " characters.");
        return cleaned;
    }

    private static String checkedIcon(String icon) { return ICONS.containsKey(icon) ? icon : ICONS.keySet().iterator().next(); }

    private static String tidy(String text) { return text == null ? "" : text.trim().replaceAll("\\s+", " "); }

    private static String key(String name) {
        return name == null ? "" : name.toLowerCase(Locale.ROOT).replaceAll("[^\\p{L}\\p{N}\\p{So}]+", "");
    }

    private static SharedPreferences settings(Context context) {
        return context.getSharedPreferences("settings", Context.MODE_PRIVATE);
    }
}
