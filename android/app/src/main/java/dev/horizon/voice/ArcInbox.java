package dev.horizon.voice;

import java.util.ArrayList;
import java.util.List;
import java.util.function.Predicate;

/** Messages sent while Arc is busy, and which of them share one reply. */
final class ArcInbox {
    static final int MAX_WAITING = 20;
    static final int MAX_CHARS = 12_000;

    static final class Item {
        final String text;
        final long sentAt;
        final long channel;
        Item(String text, long sentAt, long channel) { this.text = text; this.sentAt = sentAt; this.channel = channel; }
    }

    private ArcInbox() { }

    /**
     * The waiting messages that join the ones already being answered, in order, stopping at the first that can't.
     * People split one thought over several messages, so ordinary requests share a reply. A command the app handles
     * itself, an approval and a private request each keep a turn of their own: their exact wording decides what
     * happens, and a private one would block everything it was joined to. A reply never spans two channels.
     *
     * @param local whether the app handles this text itself, such as a saved shortcut
     * @param saved the turn is already in model history, so a live laptop reading, which must stay out of it, can't join
     */
    static List<Item> joining(List<Item> answering, List<Item> waiting, Predicate<String> local, boolean saved) {
        List<Item> all = new ArrayList<>(answering);
        List<Item> joined = new ArrayList<>();
        if (!all.isEmpty() && !shareable(join(all), local)) return joined;
        boolean live = ArcHarness.liveLaptopRequest(join(all));
        for (Item item : waiting) {
            if (all.isEmpty()) {
                all.add(item);
                joined.add(item);
                if (!shareable(item.text, local)) break;
                continue;
            }
            if (item.channel != all.get(0).channel || !shareable(item.text, local)) break;
            all.add(item);
            String text = join(all);
            // Two harmless messages can read as a private request once joined.
            if (text.length() > MAX_CHARS || !shareable(text, local)
                    || saved && !live && ArcHarness.liveLaptopRequest(text)) break;
            joined.add(item);
        }
        return joined;
    }

    static String join(List<Item> items) { return String.join("\n", texts(items)); }

    static List<String> texts(List<Item> items) {
        List<String> texts = new ArrayList<>();
        for (Item item : items) texts.add(item.text);
        return texts;
    }

    /** What the messages ask of public research: a live laptop question beside it must not switch off its checks. */
    static String research(List<String> messages) {
        List<String> rest = new ArrayList<>();
        for (String message : messages) if (!ArcHarness.liveLaptopRequest(message)) rest.add(message);
        String text = String.join("\n", rest.isEmpty() ? messages : rest);
        if (!ArcHarness.liveLaptopRequest(text)) return text;
        // A laptop question split over messages: "what's my laptop at", "temp wise".
        rest.clear();
        for (String message : messages) if (ArcRoutingLearning.isCurrentResearch(message)) rest.add(message);
        String current = String.join("\n", rest);
        return rest.isEmpty() || ArcHarness.liveLaptopRequest(current) ? text : current;
    }

    static boolean greeting(String text) {
        return text.trim().matches("(?i)(?:hey|hi|hello)(?:[, ]+arc)?[.!? ]*");
    }

    static boolean asksForFailures(String text) {
        return text.trim().matches("(?i)(?:show|list)(?: me)? (?:arc |recent )?(?:failures|diagnostics)[.!?]?");
    }

    static boolean asksForLearning(String text) { return text.trim().matches("(?i)show(?: me)? arc learning[.!?]?"); }

    static boolean resetsLearning(String text) { return text.trim().matches("(?i)(?:reset|forget) arc learning[.!?]?"); }

    private static boolean shareable(String text, Predicate<String> local) {
        return !ArcHarness.privateRequest(text) && !ArcHarness.approvesRepair(text) && !asksForFailures(text)
                && !asksForLearning(text) && !resetsLearning(text) && !local.test(text);
    }
}
