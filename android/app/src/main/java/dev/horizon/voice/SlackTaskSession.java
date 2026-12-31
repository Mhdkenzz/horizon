package dev.horizon.voice;

import java.io.IOException;
import java.math.BigDecimal;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;
import java.util.function.Function;
import java.util.function.LongSupplier;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** A Slack delivery receipt is not an agent receipt. Only the expected peer can settle its job. */
final class SlackTaskSession {
    private static final int RESULT_LIMIT = 8192;
    private static final int QUESTION_LIMIT = 500;
    private static final Pattern REASON = Pattern.compile("\"reason\"\\s*:\\s*\"((?:[^\"\\\\]|\\\\.)*+)\"");
    private static final Pattern FENCE = Pattern.compile("\\A```(?:\\w*[ \\t]*\\R\\s*|(?:json)?[ \\t]*(?=\\{\\s*[\"}]))");
    private static final Pattern FENCE_END = Pattern.compile("^[ \\t]*```[ \\t]*$|```\\s*\\z", Pattern.MULTILINE);
    private static final Pattern JSON = Pattern.compile("\\A\\s*\\{\\s*[\"}]");
    private static final String TRUNCATED = "\n\n[Result truncated]";
    private static final Pattern SLACK_LINK = Pattern.compile("<(https?://[^\\s|<>]+)\\|([^<>\\r\\n]+)>", Pattern.CASE_INSENSITIVE);
    private static final Pattern RESULT_LINK = Pattern.compile(
            "<https?://[^\\s|<>]+(?:\\|[^<>\\r\\n]*)?>?"
                    + "|&lt;https?://(?:[^\\s|<>&]|&(?!gt;))++(?:\\|(?:[^<>\\r\\n&]|&(?!gt;))*+)?(?:&gt;|>)?"
                    + "|\\bhttps?://[^\\s<>`]+", Pattern.CASE_INSENSITIVE);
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

    static final class ReplyBatch {
        final List<Reply> replies;
        final boolean complete;
        final long retryAfterMs;

        ReplyBatch(List<Reply> replies, boolean complete, long retryAfterMs) {
            this.replies = replies;
            this.complete = complete;
            this.retryAfterMs = retryAfterMs;
        }
    }

    interface Poll { ReplyBatch read() throws Exception; }
    interface Delay { void sleep(long ms) throws InterruptedException; }

    static final class RateLimit extends IOException {
        final long delayMs;
        RateLimit(long delayMs) { this.delayMs = delayMs; }
    }

    static final class ApiRejected extends IllegalStateException {
        final String code;
        ApiRejected(String code) {
            super("Slack rejected the request");
            this.code = code;
        }
    }

    private final LongSupplier clock;
    private final Delay delay;

    SlackTaskSession(LongSupplier clock, Delay delay) {
        this.clock = clock;
        this.delay = delay;
    }

    Update waitForReply(String peer, String root, String id, long timeoutMs, Poll poll,
                        Function<String, Update> result, Consumer<Update> progress, BooleanSupplier stop) {
        return waitForReply(peer, root, id, timeoutMs, poll, result, progress, stop, null);
    }

    Update waitForReply(String peer, String root, String id, long timeoutMs, Poll poll,
                        Function<String, Update> result, Consumer<Update> progress, BooleanSupplier stop,
                        ArcOrchestrator.Job job) {
        Pattern plainAnswer = populationAnswer(job);
        String resultHeader = "ARC_RESULT " + id;
        Pattern statusHeader = Pattern.compile("(ARC_(?:RESULT|CLARIFY|BLOCKED|ACCEPTED|RUNNING) " + Pattern.quote(id) + ") ");
        long deadline = clock.getAsLong() + timeoutMs;
        boolean accepted = false;
        boolean running = false;
        boolean replied = false;
        boolean pollFailed = false;
        long nextPoll = 0;
        while (clock.getAsLong() < deadline) {
            if (stopped(stop)) return cancelled(root);
            List<Reply> replies = Collections.emptyList();
            if (clock.getAsLong() >= nextPoll) {
                try {
                    ReplyBatch batch = poll.read();
                    replies = batch.replies;
                    pollFailed = !batch.complete;
                    if (batch.retryAfterMs > 0) nextPoll = clock.getAsLong() + batch.retryAfterMs;
                } catch (InterruptedException interrupted) {
                    Thread.currentThread().interrupt();
                    return cancelled(root);
                } catch (Exception failure) {
                    if (stopped(stop)) return cancelled(root);
                    long retryAfterMs = pollRetryAfter(failure);
                    if (retryAfterMs < 0) return unreadable(root);
                    pollFailed = true;
                    if (retryAfterMs > 0) nextPoll = clock.getAsLong() + retryAfterMs;
                }
            }
            if (stopped(stop)) return cancelled(root);
            for (Reply reply : replies) {
                if (!peer.equals(reply.user) || (!reply.thread.isEmpty() && !root.equals(reply.thread))
                        || !after(reply.timestamp, root)) continue;
                String text = reply.text.trim();
                int newline = text.indexOf('\n');
                String header = (newline < 0 ? text : text.substring(0, newline)).trim();
                String body = newline < 0 ? "" : text.substring(newline + 1).trim();
                // Slack's rich-text fallback can flatten the line break after a status header.
                Matcher flattened = statusHeader.matcher(text);
                if (root.equals(reply.thread) && flattened.lookingAt()) {
                    header = flattened.group(1);
                    body = text.substring(header.length()).trim();
                }
                if (("ARC_ACCEPTED " + id).equals(header) && !accepted) {
                    accepted = true;
                    progress.accept(new Update(State.ACCEPTED, root, "The agent acknowledged the Slack task."));
                } else if (("ARC_RUNNING " + id).equals(header) && !running) {
                    accepted = running = true;
                    progress.accept(new Update(State.RUNNING, root, "The agent is working on the Slack task."));
                } else if (resultHeader.equals(header) && !body.isEmpty()) {
                    return result.apply(resultBody(job, body));
                } else if (("ARC_BLOCKED " + id).equals(header)) {
                    return Update.problem(State.BLOCKED, root, blocker(body), Cause.AGENT_BLOCKED);
                } else if (("ARC_CLARIFY " + id).equals(header)) {
                    return Update.clarification(root, clarification(body));
                } else if (root.equals(reply.thread) && !text.isEmpty() && !header.startsWith("ARC_")) {
                    if (plainAnswer != null && text.length() <= RESULT_LIMIT
                            && plainAnswer.matcher(text.replace('’', '\'')).find()) {
                        return result.apply(decodeSlackText(text));
                    }
                    if (!replied) {
                        replied = true;
                        if (!accepted) progress.accept(new Update(State.REPLIED, root,
                                "The agent replied in Slack but hasn't returned a result yet."));
                    }
                }
            }
            long now = clock.getAsLong();
            long wait = Math.min(3000, Math.max(0, deadline - now));
            if (nextPoll > now) wait = Math.min(wait, nextPoll - now);
            try { delay.sleep(wait); }
            catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
                return cancelled(root);
            }
        }
        if (stopped(stop)) return cancelled(root);
        if (pollFailed) return unreadable(root);
        return Update.problem(State.TIMED_OUT, root, accepted
                ? "The agent acknowledged the Slack task but did not return a final result. It may still be working."
                : replied ? "The agent replied in Slack but did not return a usable result."
                : "Sent to Slack, but acceptance was not confirmed. Check the thread before retrying.",
                accepted || replied ? Cause.NO_RESULT : Cause.NO_ACK);
    }

    /** What the agent says stopped it. Like its questions this is its own claim: only shown, never acted on. */
    private static String blocker(String body) {
        String said = "The agent reported that it could not complete the task";
        body = decodeSlackEntities(body);
        Matcher field = REASON.matcher(body);
        // Desktop tasks answer in JSON, sometimes fenced. A name in triple backticks is no fence.
        String open = FENCE.matcher(body).replaceFirst("");
        if (!open.equals(body)) body = FENCE_END.matcher(open).replaceFirst("");
        String reason = field.find() ? unescape(field.group(1)) : JSON.matcher(body).find() ? "" : body;
        reason = reason.replaceAll("\\s+", " ").trim();
        // Cut between words, so that no link is cut short.
        if (reason.length() > QUESTION_LIMIT) reason = reason.substring(0, reason.lastIndexOf(' ', QUESTION_LIMIT) + 1).trim() + "…";
        return reason.length() < 2 ? said + "." : said + ": " + reason;
    }

    private static String unescape(String json) {
        Matcher escapes = Pattern.compile("\\\\(?:u([0-9a-fA-F]{4})|(.))").matcher(json);
        StringBuffer plain = new StringBuffer();
        while (escapes.find()) {
            String kind = escapes.group(2);
            String meant = kind == null ? String.valueOf((char) Integer.parseInt(escapes.group(1), 16)) : "nrtbf".contains(kind) ? " " : kind;
            escapes.appendReplacement(plain, Matcher.quoteReplacement(meant));
        }
        return escapes.appendTail(plain).toString();
    }

    private static String clarification(String body) {
        String question = decodeSlackEntities(body).replaceAll("\\s+", " ").trim();
        if (question.isEmpty() || question.length() > QUESTION_LIMIT) {
            return "The agent needs more detail. Restate the exact target and desired result.";
        }
        return "The agent needs more detail: " + question;
    }

    private static String resultBody(ArcOrchestrator.Job job, String body) {
        if (job != null) {
            switch (job.capability) {
                case WINDOWS: case DESKTOP_APP: case DESKTOP_STATUS: case LAPTOP_SPECS: case LAPTOP_HEALTH:
                    // Oversized evidence goes through the normal invalid-result path, not through a partial JSON parse.
                    return body.length() > RESULT_LIMIT ? "" : decodeSlackEntities(body);
                default: break;
            }
        }
        if (body.length() > RESULT_LIMIT) {
            int end = RESULT_LIMIT - TRUNCATED.length();
            // Check the original URL: a cut host or path can still look like a valid link.
            Matcher links = RESULT_LINK.matcher(body);
            while (links.find() && links.start() < end) {
                if (links.end() > end) {
                    end = links.start();
                    break;
                }
            }
            if (end > 0 && Character.isHighSurrogate(body.charAt(end - 1))) end--;
            body = body.substring(0, end) + TRUNCATED;
        }
        return decodeSlackText(body);
    }

    private static String decodeSlackText(String text) {
        Matcher links = SLACK_LINK.matcher(text);
        StringBuilder decoded = new StringBuilder(text.length());
        int start = 0;
        while (links.find()) {
            decoded.append(decodeSlackEntities(text.substring(start, links.start())));
            // Decoded angles in a label must not become link delimiters.
            String label = decodeSlackEntities(links.group(2)).replace('<', '‹').replace('>', '›').trim();
            decoded.append('<').append(decodeSlackEntities(links.group(1)));
            if (!label.isEmpty()) decoded.append('|').append(label);
            decoded.append('>');
            start = links.end();
        }
        return decoded.append(decodeSlackEntities(text.substring(start))).toString();
    }

    private static String decodeSlackEntities(String text) {
        return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&");
    }

    private static Pattern populationAnswer(ArcOrchestrator.Job job) {
        if (job == null || job.capability != ArcOrchestrator.Capability.CLOUD_LOOKUP || !publicTask(job)) return null;
        Matcher request = POPULATION_REQUEST.matcher(job.request.trim());
        if (!request.matches()) return null;
        String name = request.group(1).trim();
        // The approved query may have lost the period on the abbreviation for Saint.
        String city = name.matches("(?i)st\\.? .+")
                ? "St\\.? " + Pattern.quote(name.substring(name.indexOf(' ') + 1)) : Pattern.quote(name);
        String population = "(?:[1-9][0-9]*(?:\\.[0-9]+)? (?:million|billion)|[1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)(?![\\p{L}0-9]|,[0-9]|\\.[0-9])";
        String approximate = "(?:(?:about|around|approximately|roughly|an estimated) )?";
        return Pattern.compile("^(?:\\*{1,2})?(?:(?:" + city + "['’]s (?:estimated )?population|(?:the )?"
                + "(?:estimated )?population of " + city + ")(?:\\*{1,2})? (?:is|was) " + approximate
                + "(?:\\*{1,2})?" + population + "|" + city + "(?:\\*{1,2})? (?:has|had) " + approximate
                + "(?:\\*{1,2})?" + population + "(?:\\*{1,2})? (?:people|residents)\\b)",
                Pattern.CASE_INSENSITIVE | Pattern.UNICODE_CASE);
    }

    static boolean stopped(BooleanSupplier stop) { return Thread.currentThread().isInterrupted() || stop.getAsBoolean(); }

    // Negative means don't retry; zero means use the normal polling interval.
    static long pollRetryAfter(Exception failure) {
        if (failure instanceof RateLimit) return ((RateLimit) failure).delayMs;
        if (failure instanceof IOException) return 0;
        String code = failure instanceof ApiRejected ? ((ApiRejected) failure).code : "";
        if ("ratelimited".equals(code)) return 60_000;
        return code.matches("internal_error|fatal_error|service_unavailable|request_timeout") ? 0 : -1;
    }

    private static Update cancelled(String root) {
        return new Update(State.CANCELLED, root, "The agent may still be working on it in Slack.");
    }

    static Update unreadable(String root) {
        return Update.problem(State.FAILED, root, "Sent to Slack, but replies could not be read. Check the thread before retrying.", Cause.UNREADABLE_THREAD);
    }

    static Update failedSend(Exception failure) {
        String code = failure instanceof ApiRejected ? ((ApiRejected) failure).code : "";
        if (failure instanceof RateLimit || "ratelimited".equals(code)) {
            return Update.problem(State.FAILED, "", "Slack rate-limited Arc. Nothing was sent. Try again later.", Cause.RATE_LIMITED);
        }
        if (failure instanceof ApiRejected && !code.matches("internal_error|fatal_error|service_unavailable|request_timeout|unknown_error")) {
            if (code.matches("invalid_auth|not_authed|token_revoked|token_expired|account_inactive")) {
                return Update.problem(State.FAILED, "", "Slack rejected Arc's bot token. Nothing was sent.", Cause.AUTH);
            }
            if (code.matches("missing_scope|not_in_channel|channel_not_found|is_archived|restricted_action")) {
                return Update.problem(State.FAILED, "", "Slack denied posting to the selected channel. Nothing was sent.", Cause.ACCESS);
            }
            return Update.problem(State.FAILED, "", "Slack rejected the task. Nothing was sent.", Cause.SLACK_REJECTED);
        }
        return Update.problem(State.FAILED, "", "Slack did not confirm delivery. Check the channel before retrying.", Cause.UNCONFIRMED_DELIVERY);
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
                case ACCOUNT_LOOKUP:
                    return true;  // Read-only, and already checked for credentials.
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
            case ACCOUNT_LOOKUP: task = " to check your email or calendar"; break;
            default: task = " to look up that public information";
        }
        return new Update(State.SENT, root, "I messaged " + agent + " in Slack" + task + ". I’m waiting for a reply.");
    }
}
