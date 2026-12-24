package dev.horizon.voice;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static dev.horizon.voice.ArcOrchestrator.Capability;
import static dev.horizon.voice.ArcOrchestrator.Job;
import static dev.horizon.voice.ArcOrchestrator.Plan;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** Local skills and bounded, user-owned lessons. Learned text never changes capability policy. */
final class ArcDelegationSkills {
    private static final int LIMIT = 24;
    private static final long CLARIFICATION_TTL = 7L * 24 * 60 * 60 * 1000;
    private static final String LEAD = "(?:(?:please|arc,?|(?:can|could|would) you)\\s+)*";
    private static final String HERMES = "(?:(?:ask|tell) hermes to |hermes,? +)";
    private static final String DEVICE = "(?:(?:my|the|this) )?(?:laptop|computer|desktop|pc)";
    private static final Pattern LOCAL = Pattern.compile("\\b(?:on|from|in) (?:" + DEVICE + "|(?:my )?downloads(?: folder)?|(?:my )?home folder)\\b");
    private static final Pattern APP = Pattern.compile("^" + LEAD + "(?:" + HERMES + ")?(?:open(?: up)?|launch|start ?up|bring up) (?:the )?"
            + "([\\p{L}][\\p{L}\\p{N} -]{0,49}?)(?: app)?(?: on " + DEVICE + ")?[.!]?$", Pattern.CASE_INSENSITIVE);
    private static final Pattern STATUS = Pattern.compile("^" + LEAD + "(?:" + HERMES + ")?(?:what(?:'s| is) (?:open|running)|"
            + "(?:show|list|check)(?: me)? (?:the |my )?(?:open (?:apps|windows)|running apps))(?: on " + DEVICE + ")?[?.!]?$");
    private static final Pattern NAMED_STATUS = Pattern.compile("^" + LEAD + "(?:" + HERMES + ")?is (?:the )?"
            + "([\\p{L}][\\p{L}\\p{N} -]{0,49}?)(?: app)? (?:open|running) on " + DEVICE + "[?.!]?$",
            Pattern.CASE_INSENSITIVE);
    private static final Pattern ACTION = Pattern.compile("^" + LEAD + "(?:" + HERMES + ")?"
            + "(?:open|launch|start ?up|bring up|close|find|search|show|list|check|read|write|copy|move|delete|run|install|restart|switch|turn|"
            + "what(?:'s| is| are)|which)\\b");
    private static final Pattern NAMED = Pattern.compile("^" + LEAD + HERMES);
    private static final Pattern TEACH = Pattern.compile("^remember\\s*:?\\s*\"([^\"\\r\\n]{2,64})\"\\s+means\\s+\"([^\"\\r\\n]{1,240})\"[.!]?$", Pattern.CASE_INSENSITIVE);
    private static final Pattern TEACH_VOICE = Pattern.compile("^remember (?:that )?([^\"\\r\\n]{2,64}?) means ([^\"\\r\\n]{1,240})$", Pattern.CASE_INSENSITIVE);

    static Job computer(String part) {
        String text = normalize(part);
        if (statusApp(part) != null) return new Job(Capability.DESKTOP_STATUS, part);
        boolean explicit = LOCAL.matcher(text).find() || NAMED.matcher(text).find();
        if (!explicit || !ACTION.matcher(text).find()) return null;
        String app = appName(part);
        if (app != null) return new Job(Capability.DESKTOP_APP, part);
        if (STATUS.matcher(text).matches()) return new Job(Capability.DESKTOP_STATUS, "Report the currently open app windows on the laptop, without reading their contents.");
        return new Job(Capability.DESKTOP_OTHER, part);
    }

    static String statusApp(String request) {
        Matcher match = NAMED_STATUS.matcher(request.trim());
        if (!match.matches()) return null;
        String app = match.group(1).trim();
        return normalize(app).matches(".*\\b(?:my|our|and|then|in|on|from|file|folder|window|tab|document)\\b.*")
                ? null : app;
    }

    static String appName(String request) {
        Matcher match = APP.matcher(request.trim());
        if (!match.matches()) return null;
        String app = match.group(1).trim();
        if (normalize(app).matches(".*\\b(?:my|and|then|on|in|from|file|folder|url|website|browser|terminal|shell|command|script|settings)\\b.*")) return null;
        return app;
    }

    static Plan localOverride(String request, Lessons lessons) {
        String normalized = normalize(request);
        if (normalized.equals("forget delegation shortcuts") || normalized.equals("forget delegation lessons")) {
            lessons.entries.clear();
            return local("I forgot the delegation shortcuts and lessons on this phone.");
        }
        String text = request.trim().replace('“', '"').replace('”', '"');
        Matcher teach = TEACH.matcher(text);
        if (!teach.matches()) teach = TEACH_VOICE.matcher(text);
        if (teach.matches()) {
            String phrase = normalize(teach.group(1));
            String example = teach.group(2).trim();
            Plan target = ArcOrchestrator.plan(example);
            Plan trigger = ArcOrchestrator.plan(phrase);
            if (phrase.length() < 2 || !trigger.jobs.isEmpty() || trigger.reply != null || trigger.lookupFallback != null
                    || !learnable(target)) {
                return local("I can only remember shortcuts for one clear, supported delegation, under a phrase that doesn't already do something.");
            }
            lessons.put("alias:" + phrase, example);
            return local("I'll remember that shortcut on this phone. Nothing was run.");
        }
        String example = lessons.entries.get("alias:" + normalized);
        if (example == null) return null;
        Plan candidate = ArcOrchestrator.plan(example);
        return learnable(candidate) ? withLessons(candidate, lessons) : null;
    }

    static Plan plan(String request, Lessons lessons) {
        Plan local = localOverride(request, lessons);
        return local != null ? local : withLessons(ArcOrchestrator.plan(request), lessons);
    }

    static Plan withLessons(Plan plan, Lessons lessons) {
        for (Job job : plan.jobs) {
            if (lessons.needsDetails(job)) {
                return local(job.capability.agent + " needed more detail last time. Please restate the task with the exact target and result you want. Nothing was rerun.");
            }
        }
        return plan;
    }

    private static Plan local(String reply) { return new Plan(Collections.emptyList(), reply, true); }

    private static boolean learnable(Plan plan) {
        return plan.jobs.size() == 1 && plan.jobs.get(0).capability != Capability.DESKTOP_OTHER;
    }

    private static String normalize(String input) {
        return input.trim().toLowerCase(Locale.ROOT).replace('’', '\'').replaceAll("[.!?]+$", "").replaceAll("\\s+", " ");
    }

    static final class Lessons {
        private final LinkedHashMap<String, String> entries = new LinkedHashMap<>();

        static Lessons restore(Map<String, String> snapshot) {
            Lessons lessons = new Lessons();
            for (Map.Entry<String, String> entry : snapshot.entrySet()) lessons.put(entry.getKey(), entry.getValue());
            return lessons;
        }

        Map<String, String> snapshot() { return new LinkedHashMap<>(entries); }

        void observe(Job job, Update outcome) {
            if (outcome.needsClarification && !outcome.remoteId.isEmpty()) {
                put(fingerprint(job), Long.toString(System.currentTimeMillis() + CLARIFICATION_TTL));
            }
        }

        private boolean needsDetails(Job job) {
            String key = fingerprint(job);
            String expiry = entries.get(key);
            if (expiry != null) {
                try { if (Long.parseLong(expiry) > System.currentTimeMillis()) return true; }
                catch (NumberFormatException ignored) { }
                entries.remove(key);
            }
            return false;
        }

        private void put(String key, String value) {
            if (key.length() > 80 || value.length() > 240) return;
            entries.remove(key);
            entries.put(key, value);
            if (entries.size() > LIMIT) entries.remove(entries.keySet().iterator().next());
        }

        private static String fingerprint(Job job) {
            try {
                byte[] hash = MessageDigest.getInstance("SHA-256").digest((job.capability + ":" + normalize(job.request))
                        .getBytes(StandardCharsets.UTF_8));
                char[] hex = "0123456789abcdef".toCharArray();
                StringBuilder key = new StringBuilder("clarify:");
                for (byte b : hash) key.append(hex[(b & 255) >>> 4]).append(hex[b & 15]);
                return key.toString();
            } catch (NoSuchAlgorithmException unavailable) {
                throw new IllegalStateException(unavailable);
            }
        }
    }
}
