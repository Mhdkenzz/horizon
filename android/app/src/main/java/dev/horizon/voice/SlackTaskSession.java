package dev.horizon.voice;

import java.math.BigDecimal;
import java.util.List;
import java.util.Locale;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;
import java.util.function.Function;
import java.util.function.LongConsumer;
import java.util.function.LongSupplier;
import java.util.function.Supplier;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** A Slack delivery receipt is not an agent receipt. Only the expected peer can settle its job. */
final class SlackTaskSession {
    private static final Pattern POPULATION_REQUEST = Pattern.compile(
            "(?i)^(?:please )?(?:(?:ask|tell) boris to )?look up (?:the )?population of ([\\p{L}][\\p{L} .'-]{0,39}?)[?.!]?$",
            Pattern.UNICODE_CASE);
    static final class Reply {
        final String user, thread, timestamp, text;
        Reply(String user, String thread, String timestamp, String text) {
            this.user = user;
            this.thread = thread;
            this.timestamp = timestamp;
            this.text = text;
        }
    }

    private final LongSupplier clock;
    private final LongConsumer delay;

    SlackTaskSession(LongSupplier clock, LongConsumer delay) {
        this.clock = clock;
        this.delay = delay;
    }

    Update waitForReply(String peer, String root, String id, long timeoutMs, Supplier<List<Reply>> poll,
                        Function<String, Update> result, Consumer<Update> progress, BooleanSupplier stop) {
        return waitForReply(peer, root, id, timeoutMs, poll, result, progress, stop, null);
    }

    Update waitForReply(String peer, String root, String id, long timeoutMs, Supplier<List<Reply>> poll,
                        Function<String, Update> result, Consumer<Update> progress, BooleanSupplier stop,
                        ArcOrchestrator.Job job) {
        Pattern plainAnswer = populationAnswer(job);
        String resultHeader = "ARC_RESULT " + id;
        long deadline = clock.getAsLong() + timeoutMs;
        boolean accepted = false;
        boolean running = false;
        boolean replied = false;
        while (clock.getAsLong() < deadline) {
            if (stop.getAsBoolean()) return cancelled(root);
            List<Reply> replies = poll.get();
            if (stop.getAsBoolean()) return cancelled(root);
            for (Reply reply : replies) {
                if (!peer.equals(reply.user) || (!reply.thread.isEmpty() && !root.equals(reply.thread))
                        || !after(reply.timestamp, root)) continue;
                String text = reply.text.trim();
                int newline = text.indexOf('\n');
                String header = (newline < 0 ? text : text.substring(0, newline)).trim();
                String body = newline < 0 ? "" : text.substring(newline + 1).trim();
                // Slack's rich-text fallback can flatten the line break after the result header.
                if (root.equals(reply.thread) && header.startsWith(resultHeader + " ")) {
                    header = resultHeader;
                    body = text.substring(resultHeader.length()).trim();
                }
                if (("ARC_ACCEPTED " + id).equals(header) && !accepted) {
                    accepted = true;
                    progress.accept(new Update(State.ACCEPTED, root, "The agent acknowledged the Slack task."));
                } else if (("ARC_RUNNING " + id).equals(header) && !running) {
                    accepted = running = true;
                    progress.accept(new Update(State.RUNNING, root, "The agent is working on the Slack task."));
                } else if (resultHeader.equals(header) && !body.isEmpty() && body.length() <= 8192) {
                    return result.apply(body);
                } else if (("ARC_BLOCKED " + id).equals(header)) {
                    return Update.problem(State.BLOCKED, root, "The agent reported that it could not complete the task.", Cause.AGENT_BLOCKED);
                } else if (("ARC_CLARIFY " + id).equals(header)) {
                    return Update.clarification(root, "The agent needs more detail. Restate the exact target and desired result.");
                } else if (root.equals(reply.thread) && !text.isEmpty() && !header.startsWith("ARC_")) {
                    if (plainAnswer != null && text.length() <= 8192 && plainAnswer.matcher(text).find()) {
                        return result.apply(text);
                    }
                    if (!replied) {
                        replied = true;
                        if (!accepted) progress.accept(new Update(State.REPLIED, root,
                                "The agent replied in Slack but hasn't returned a result yet."));
                    }
                }
            }
            delay.accept(Math.min(3000, Math.max(0, deadline - clock.getAsLong())));
        }
        if (stop.getAsBoolean()) return cancelled(root);
        return Update.problem(State.TIMED_OUT, root, accepted
                ? "The agent acknowledged the Slack task but did not return a final result. It may still be working."
                : replied ? "The agent replied in Slack but did not return a usable result."
                : "Sent to Slack, but acceptance was not confirmed. Check the thread before retrying.",
                accepted || replied ? Cause.NO_RESULT : Cause.NO_ACK);
    }

    private static Pattern populationAnswer(ArcOrchestrator.Job job) {
        if (job == null || job.capability != ArcOrchestrator.Capability.CLOUD_LOOKUP || !publicTask(job)) return null;
        Matcher request = POPULATION_REQUEST.matcher(job.request.trim());
        if (!request.matches()) return null;
        String city = Pattern.quote(request.group(1).trim());
        String population = "(?:[1-9][0-9]*(?:\\.[0-9]+)? (?:million|billion)|[1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)(?![\\p{L}0-9]|,[0-9]|\\.[0-9])";
        String approximate = "(?:(?:about|around|approximately|roughly|an estimated) )?";
        return Pattern.compile("^(?:\\*{1,2})?(?:(?:" + city + "['’]s (?:estimated )?population|(?:the )?"
                + "(?:estimated )?population of " + city + ")(?:\\*{1,2})? (?:is|was) " + approximate
                + "(?:\\*{1,2})?" + population + "|" + city + "(?:\\*{1,2})? (?:has|had) " + approximate
                + "(?:\\*{1,2})?" + population + "(?:\\*{1,2})? (?:people|residents)\\b)",
                Pattern.CASE_INSENSITIVE | Pattern.UNICODE_CASE);
    }

    private static Update cancelled(String root) {
        return new Update(State.CANCELLED, root, "Arc stopped waiting. The agent may still be working in Slack.");
    }

    private static boolean after(String timestamp, String root) {
        return timestamp.matches("[0-9]{1,16}\\.[0-9]{1,9}")
                && new BigDecimal(timestamp).compareTo(new BigDecimal(root)) > 0;
    }

    static boolean privateChannel(boolean privateFlag, boolean shared, boolean external, boolean orgShared,
                                  boolean archived, boolean member, boolean threadOnly) {
        return privateFlag && !shared && !external && !orgShared && !archived && member && !threadOnly;
    }

    static boolean publicTask(ArcOrchestrator.Job job) {
        if (job.capability == ArcOrchestrator.Capability.DESKTOP_STATUS) {
            String app = ArcDelegationSkills.statusApp(job.request);
            return app != null && app.toLowerCase(Locale.ROOT).matches("calculator|clock");
        }
        return job.capability == ArcOrchestrator.Capability.CLOUD_LOOKUP && job.publicLookup
                && job.request.trim().matches("(?i)(?:please )?(?:(?:ask|tell) boris to )?look up (?:the )?"
                        + "(?:population of|(?:current )?weather in|time in) [\\p{L}][\\p{L} .'-]{0,39}[?.!]?")
                && !job.request.matches("(?i).*\\b(?:secret|credentials?|passwords?|tokens?|address|private)\\b.*");
    }

    static boolean publicChannelAllows(String channel, String limitedChannel, String expandedChannel, ArcOrchestrator.Job job) {
        if (channel.isEmpty()) return false;
        if (channel.equals(expandedChannel)) {
            switch (job.capability) {
                case DESKTOP_APP: case DESKTOP_STATUS: case WINDOWS:
                case LAPTOP_SPECS: case LAPTOP_HEALTH: case HERMES_REPAIR:
                    return !ArcHarness.privateRequest(job.request);
                case CLOUD_LOOKUP:
                    return job.publicLookup && !ArcHarness.privateRequest(job.request);
                default: return false;
            }
        }
        return channel.equals(limitedChannel) && publicTask(job);
    }

    static Update sent(ArcOrchestrator.Job job, String root) {
        String agent = job.capability.desktop() ? "Hermes" : "Boris";
        String task;
        switch (job.capability) {
            case WINDOWS: task = " to handle your window layout"; break;
            case LAPTOP_SPECS: task = " to read your laptop specs"; break;
            case LAPTOP_HEALTH: task = " to check your laptop now"; break;
            case HERMES_REPAIR: task = " to diagnose and correct the previous reply"; break;
            case DESKTOP_APP: task = " to open " + ArcDelegationSkills.appName(job.request); break;
            case DESKTOP_STATUS:
                String app = ArcDelegationSkills.statusApp(job.request);
                task = app == null ? " to check what’s open on your laptop" : " to check whether " + app + " is open";
                break;
            default: task = " to look up that public information";
        }
        return new Update(State.SENT, root, "I messaged " + agent + " in Slack" + task + ". I’m waiting for a reply.");
    }
}
