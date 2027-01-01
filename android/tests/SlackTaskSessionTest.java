package dev.horizon.voice;

import java.io.IOException;
import java.net.SocketException;
import java.net.SocketTimeoutException;
import java.util.ArrayList;
import java.util.List;
import java.util.Arrays;
import java.util.concurrent.atomic.AtomicLong;

import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;
import static dev.horizon.voice.SlackTaskSession.ReplyBatch;

public final class SlackTaskSessionTest {
    private static final String PEER = "U12345678";
    private static final String ROOT = "1796475127.026169";
    private static final String ID = "8d95dd07-1845-4016-b6fe-71437fb14612";

    public static void main(String[] args) {
        retriesTransientPollFailures();
        distinguishesUnreadableAndEmptyThreads();
        usesPartialRepliesWithoutTreatingThemAsAFullRead();
        stopsPollingOnCancellationOrInterruption();
        distinguishesRejectedFromUnconfirmedPosts();
        settlesOversizedResults();
        dropsLinksThatCrossTheResultLimit();
        saysWhatBlockedTheAgent();
        AtomicLong ticks = new AtomicLong();
        List<State> progress = new ArrayList<>();
        Update result = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 30_000,
                () -> fullRead(
                        reply("U99999999", ROOT, "ARC_RESULT " + ID + "\nWrong agent"),
                        reply(PEER, "1796475111.000000", "ARC_RESULT " + ID + "\nWrong thread"),
                        reply(PEER, ROOT, "ARC_RESULT unrelated\nWrong job"),
                        reply(PEER, "", ticks.get() == 0 ? "ARC_ACCEPTED " + ID : "ARC_RESULT " + ID + "\nObserved")),
                body -> new Update(State.COMPLETED, ROOT, body), update -> progress.add(update.state), () -> false);
        check(result.state == State.COMPLETED && "Observed".equals(result.detail), "Only a correlated final reply counts");
        check(progress.equals(Arrays.asList(State.ACCEPTED)), "Only a correlated acknowledgment marks acceptance");

        ticks.set(0);
        progress.clear();
        Update timeout = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 1,
                () -> fullRead(reply(PEER, ROOT, "Boris here. I got your message directly from the Arc bot.")),
                body -> { throw new AssertionError("Receipt is not a result"); }, update -> progress.add(update.state), () -> false);
        check(timeout.state == State.TIMED_OUT && timeout.detail.contains("replied in Slack"),
                "Report the real reply even when it doesn't finish the task");
        check(progress.size() == 1 && !progress.contains(State.ACCEPTED), "Receipt is progress, not acceptance");

        ArcOrchestrator.Job chicago = ArcOrchestrator.plan("Ask Boris to look up the population of Chicago").jobs.get(0);
        String cityPopulation = "Chicago's population is 2,721,308 (2024 estimate).";
        String answer = cityPopulation + " See age groups &lt;18 &amp; &gt;65.";
        String decodedAnswer = cityPopulation + " See age groups <18 & >65.";
        ticks.set(0);
        Update lookup = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, chicago.id, 30_000,
                () -> fullRead(
                        reply("U99999999", ROOT, answer),
                        reply(PEER, "1796475111.000000", answer),
                        reply(PEER, "", answer),
                        reply(PEER, ROOT, "The population of Boston is 675,647."),
                        reply(PEER, ROOT, "I'll look up the population of Chicago. Task ID " + chicago.id),
                        reply(PEER, ROOT, "I couldn't verify Chicago's population. An old source says 2,000,000."),
                        reply(PEER, ROOT, "```\nARC_RESULT wrong-task\n" + answer + "\n```"),
                        reply(PEER, ROOT, ticks.get() == 0 ? "Boris here. I got your message." : answer)),
                body -> new Update(State.COMPLETED, ROOT, body), update -> {}, () -> false, chicago);
        check(lookup.state == State.COMPLETED && decodedAnswer.equals(lookup.detail) && ticks.get() > 0,
                "Only a plain population answer for the requested city from the expected agent and thread finishes the lookup");

        ticks.set(0);
        Update flattened = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, chicago.id, 1,
                () -> fullRead(reply(PEER, ROOT, "ARC_RESULT " + chicago.id + "0 Wrong task"),
                        reply(PEER, ROOT, "ARC_RESULT " + chicago.id + " " + answer)),
                body -> new Update(State.COMPLETED, ROOT, body), update -> {}, () -> false, chicago);
        check(flattened.state == State.COMPLETED && decodedAnswer.equals(flattened.detail),
                "Accept Slack's flattened result only with the exact task ID and a nonempty body");

        for (String separator : List.of("\n", " ")) {
            ticks.set(0);
            Update question = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 30_000,
                    () -> fullRead(reply(PEER, ROOT, "ARC_CLARIFY " + ID + "0" + separator + "Wrong task"),
                            reply(PEER, ROOT, "ARC_CLARIFY " + ID + separator + "Which library, Foo &amp; Bar?")),
                    body -> { throw new AssertionError("A question is not a result"); }, update -> {}, () -> false);
            check(question.needsClarification && question.detail.endsWith("Which library, Foo & Bar?") && ticks.get() == 0,
                    "Show the agent's question at once, even when Slack flattens its header line");
            Update blocked = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 30_000,
                    () -> fullRead(reply(PEER, ROOT, "ARC_BLOCKED " + ID + separator + "No access")),
                    body -> { throw new AssertionError("A blocker is not a result"); }, update -> {}, () -> false);
            check(blocked.cause == Cause.AGENT_BLOCKED && ticks.get() == 0, "Recognize a blocker with text after its header");
            check(blocked.detail.endsWith(": No access"), "Say what blocked the agent");
        }

        Update stopped = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 30_000,
                () -> { throw new AssertionError(); }, body -> { throw new AssertionError(); }, update -> { }, () -> true);
        check(stopped.state == State.CANCELLED && stopped.detail.contains("may still"), "Stop waiting is not remote cancellation");
        check(SlackTaskSession.privateChannel(true, false, false, false, false, true, false), "A private, joined channel is allowed");
        check(!SlackTaskSession.privateChannel(false, false, false, false, false, true, false), "Public channels do not pass the private-channel check");
        check(!SlackTaskSession.privateChannel(true, true, true, false, false, true, false), "Never post to a Slack Connect channel");
        check(!SlackTaskSession.privateChannel(true, false, false, false, false, false, false), "Arc must be a member");
        ArcOrchestrator.Job status = ArcOrchestrator.plan("Is Calculator open on my laptop?").jobs.get(0);
        check(status.capability == ArcOrchestrator.Capability.DESKTOP_STATUS,
                "A named app check belongs to Hermes");
        check("Calculator".equals(ArcDelegationSkills.statusApp(status.request)), "Only the named app is checked");
        check(SlackTaskSession.publicTask(status), "A bounded app check is safe for an approved public channel");
        check(!SlackTaskSession.publicTask(ArcOrchestrator.plan("What's open on my laptop?").jobs.get(0)),
                "The previous limited opt-in does not allow desktop inventories");
        ArcOrchestrator.Job health = new ArcOrchestrator.Job(ArcOrchestrator.Capability.LAPTOP_HEALTH, "");
        ArcOrchestrator.Job repair = new ArcOrchestrator.Job(ArcOrchestrator.Capability.HERMES_REPAIR, ROOT);
        ArcOrchestrator.Job privateMail = new ArcOrchestrator.Job(ArcOrchestrator.Capability.GMAIL, "Check inbox");
        ArcOrchestrator.Job research = new ArcOrchestrator.Job(ArcOrchestrator.Capability.CLOUD_LOOKUP, "Look up 1B models", true);
        check(!SlackTaskSession.publicChannelAllows("current", "current", "", health), "Old limited consent cannot authorize laptop health");
        check(!SlackTaskSession.publicChannelAllows("current", "current", "other", health), "Expanded consent is tied to this channel");
        check(SlackTaskSession.publicChannelAllows("current", "", "current", health)
                && SlackTaskSession.publicChannelAllows("current", "", "current", repair)
                && SlackTaskSession.publicChannelAllows("current", "", "current", research), "Explicit opt-in allows all supported tools in this channel");
        check(!SlackTaskSession.publicChannelAllows("current", "", "current", privateMail)
                && !SlackTaskSession.publicChannelAllows("current", "", "current",
                        new ArcOrchestrator.Job(ArcOrchestrator.Capability.CLOUD_LOOKUP, "Look up my password", true)),
                "Expanded handoffs do not send private account data or credentials");
        ArcOrchestrator.Job account = ArcHarness.accountPlan("anything new in my inbox?").jobs.get(0);
        check(SlackTaskSession.publicChannelAllows("current", "current", "current", account)
                && !SlackTaskSession.publicChannelAllows("current", "current", "", account), "Email questions need the expanded opt-in");
        check(SlackTaskSession.sent(status, ROOT).detail.equals(
                "I messaged Hermes in Slack to check whether Calculator is open. I’m waiting for a reply."),
                "Say what was sent without claiming the agent accepted");
        check("Hermes says: Calculator is open.".equals(ArcOrchestrator.report(status,
                new Update(State.COMPLETED, ROOT, "Calculator is open."))), "Deliver the reply separately");
        check(ArcOrchestrator.plan("Ask Boris to look up the population of Chicago").jobs.get(0).publicLookup,
                "An explicit public web request can go to Boris");
        check(SlackTaskSession.publicTask(ArcOrchestrator.plan("Ask Boris to look up the population of Chicago").jobs.get(0)),
                "City lookups can use the approved workspace-wide channel");
        check(!SlackTaskSession.publicTask(ArcOrchestrator.plan("Ask Boris to look up Jane Doe's details").jobs.get(0)),
                "Free-form people lookups are not allowed in the workspace-wide channel");
        check(!ArcOrchestrator.plan("Ask Boris to look up my itinerary in Google Drive").jobs.get(0).publicLookup,
                "A personal cloud lookup must not use Slack");
        check(ArcOrchestrator.plan("Look up my account password").lookupFallback == null,
                "An ambiguous private lookup must not leave the phone");
        System.out.println("Slack task correlation tests passed");
    }

    private static void retriesTransientPollFailures() {
        AtomicLong ticks = new AtomicLong();
        Update result = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 30_000, () -> {
            if (ticks.get() == 0) throw new SocketTimeoutException();
            if (ticks.get() == 3000) throw new SocketException("Connection reset");
            if (ticks.get() == 6000) throw new IOException("Slack returned HTTP 503");
            if (ticks.get() == 9000) throw new SlackTaskSession.ApiRejected("internal_error");
            if (ticks.get() == 12000) throw new SlackTaskSession.RateLimit(5000);
            check(ticks.get() == 17000, "Respect Retry-After before polling again");
            return fullRead(reply(PEER, ROOT, "ARC_RESULT " + ID + "\nObserved"));
        }, body -> new Update(State.COMPLETED, ROOT, body), update -> {}, () -> false);
        check(result.state == State.COMPLETED && "Observed".equals(result.detail), "A transient poll failure must not lose a later result");
    }

    private static void distinguishesUnreadableAndEmptyThreads() {
        for (Cause expected : List.of(Cause.UNREADABLE_THREAD, Cause.NO_ACK)) {
            AtomicLong ticks = new AtomicLong();
            Update outcome = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 7000, () -> {
                if (ticks.get() == 0 || expected == Cause.UNREADABLE_THREAD) throw new SocketTimeoutException();
                return fullRead();
            }, body -> { throw new AssertionError(); }, update -> {}, () -> false);
            check(outcome.cause == expected && ticks.get() == 7000, "Only a successful poll clears the unreadable-thread status");
            if (expected == Cause.UNREADABLE_THREAD) {
                check(outcome.state == State.FAILED && ROOT.equals(outcome.remoteId)
                        && outcome.detail.contains("replies could not be read"), "Don't claim acceptance was missing when reads failed");
            }
        }
        AtomicLong ticks = new AtomicLong();
        Update limited = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 10_000, () -> {
            check(ticks.get() == 0, "Don't read during a rate limit that outlasts the deadline");
            throw new SlackTaskSession.RateLimit(60_000);
        }, body -> { throw new AssertionError(); }, update -> {}, () -> false);
        check(limited.cause == Cause.UNREADABLE_THREAD, "A skipped poll is not a successful empty read");

        Update permanent = new SlackTaskSession(ticks::get, duration -> { throw new AssertionError("Don't retry a rejected poll"); })
                .waitForReply(PEER, ROOT, ID, 30_000, () -> { throw new SlackTaskSession.ApiRejected("missing_scope"); },
                        body -> { throw new AssertionError(); }, update -> {}, () -> false);
        check(permanent.cause == Cause.UNREADABLE_THREAD, "An API rejection ends polling immediately");
    }

    private static void usesPartialRepliesWithoutTreatingThemAsAFullRead() {
        for (long retryAfter : new long[]{0, 5000}) {
            Update result = new SlackTaskSession(() -> 0, ms -> { throw new AssertionError("The result ends polling"); })
                    .waitForReply(PEER, ROOT, ID, 30_000,
                            () -> new ReplyBatch(List.of(reply(PEER, ROOT, "ARC_RESULT " + ID + "\nObserved")), false, retryAfter),
                            body -> new Update(State.COMPLETED, ROOT, body), update -> {}, () -> false);
            check(result.state == State.COMPLETED && "Observed".equals(result.detail), "A result from an incomplete read still settles the task");
        }
        AtomicLong ticks = new AtomicLong();
        Update partial = new SlackTaskSession(ticks::get, ticks::addAndGet)
                .waitForReply(PEER, ROOT, ID, 4000, () -> new ReplyBatch(List.of(), false, 5000),
                        body -> { throw new AssertionError(); }, update -> {}, () -> false);
        check(partial.cause == Cause.UNREADABLE_THREAD && ticks.get() == 4000, "Don't infer a lack of acceptance from an incomplete read");

        ticks.set(0);
        Update recovered = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 6000, () -> {
            if (ticks.get() == 0) return new ReplyBatch(List.of(), false, 5000);
            check(ticks.get() == 5000, "Honor Retry-After even when earlier pages were readable");
            return fullRead();
        }, body -> { throw new AssertionError(); }, update -> {}, () -> false);
        check(recovered.cause == Cause.NO_ACK, "A subsequent full read can confirm there was no acknowledgment");

        ticks.set(0);
        List<State> progress = new ArrayList<>();
        Update rejected = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 30_000, () -> {
            if (ticks.get() == 0) return new ReplyBatch(List.of(reply(PEER, ROOT, "ARC_ACCEPTED " + ID)), false, 0);
            check(ticks.get() == 3000, "A first-page rejection ends the next poll without another retry");
            throw new SlackTaskSession.ApiRejected("missing_scope");
        }, body -> { throw new AssertionError(); }, update -> progress.add(update.state), () -> false);
        check(progress.equals(List.of(State.ACCEPTED)) && rejected.cause == Cause.UNREADABLE_THREAD && ticks.get() == 3000,
                "Keep progress from the partial read, then stop on permanent rejection of the first page");
    }

    private static void stopsPollingOnCancellationOrInterruption() {
        AtomicLong ticks = new AtomicLong();
        Update cancelled = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 30_000, () -> {
            check(ticks.get() == 0, "Cancellation wins over further retries");
            throw new SlackTaskSession.RateLimit(60_000);
        }, body -> { throw new AssertionError(); }, update -> {}, () -> ticks.get() >= 3000);
        check(cancelled.state == State.CANCELLED && ticks.get() == 3000, "Cancellation does not wait out a rate limit");

        try {
            Update interrupted = new SlackTaskSession(ticks::get, ms -> { throw new InterruptedException(); })
                    .waitForReply(PEER, ROOT, ID, 30_000, SlackTaskSessionTest::fullRead,
                            body -> { throw new AssertionError(); }, update -> {}, () -> false);
            check(interrupted.state == State.CANCELLED && Thread.currentThread().isInterrupted(), "Interrupted wait stops and preserves interrupt");
            Update alreadyInterrupted = new SlackTaskSession(ticks::get, ticks::addAndGet)
                    .waitForReply(PEER, ROOT, ID, 30_000, () -> { throw new AssertionError("Don't poll when interrupted"); },
                            body -> { throw new AssertionError(); }, update -> {}, () -> false);
            check(alreadyInterrupted.state == State.CANCELLED, "Stop before any poll on an interrupted thread");
        } finally {
            Thread.interrupted();
        }
        try {
            Update interrupted = new SlackTaskSession(ticks::get, ms -> { throw new AssertionError(); })
                    .waitForReply(PEER, ROOT, ID, 30_000, () -> { throw new InterruptedException(); },
                            body -> { throw new AssertionError(); }, update -> {}, () -> false);
            check(interrupted.state == State.CANCELLED && Thread.currentThread().isInterrupted(), "An interrupted poll is not a temporary read failure");
        } finally {
            Thread.interrupted();
        }
    }

    private static void distinguishesRejectedFromUnconfirmedPosts() {
        for (Update rejected : List.of(SlackTaskSession.failedSend(new SlackTaskSession.RateLimit(1000)),
                SlackTaskSession.failedSend(new SlackTaskSession.ApiRejected("invalid_auth")),
                SlackTaskSession.failedSend(new SlackTaskSession.ApiRejected("not_in_channel")),
                SlackTaskSession.failedSend(new SlackTaskSession.ApiRejected("msg_too_long")))) {
            check(rejected.state == State.FAILED && rejected.remoteId.isEmpty() && rejected.detail.contains("Nothing was sent"),
                    "A definite Slack rejection is not an ambiguous delivery");
        }
        check(SlackTaskSession.failedSend(new SlackTaskSession.RateLimit(1000)).cause == Cause.RATE_LIMITED
                && SlackTaskSession.failedSend(new SlackTaskSession.ApiRejected("invalid_auth")).cause == Cause.AUTH
                && SlackTaskSession.failedSend(new SlackTaskSession.ApiRejected("not_in_channel")).cause == Cause.ACCESS
                && SlackTaskSession.failedSend(new SlackTaskSession.ApiRejected("msg_too_long")).cause == Cause.SLACK_REJECTED,
                "Report the appropriate cause without echoing Slack's error text");
        for (Exception failure : List.of(new SocketTimeoutException(), new IllegalStateException("Unconfirmed Slack receipt"))) {
            Update outcome = SlackTaskSession.failedSend(failure);
            check(outcome.cause == Cause.UNCONFIRMED_DELIVERY && !outcome.detail.contains("Nothing was sent"),
                    "A timeout or bad receipt doesn't prove the post was rejected");
        }
        for (String code : List.of("internal_error", "fatal_error", "service_unavailable", "request_timeout", "unknown_error")) {
            Update outcome = SlackTaskSession.failedSend(new SlackTaskSession.ApiRejected(code));
            check(outcome.state == State.FAILED && outcome.remoteId.isEmpty() && outcome.cause == Cause.UNCONFIRMED_DELIVERY
                    && outcome.detail.contains("Check the channel") && !outcome.detail.contains("Nothing was sent"),
                    "Slack may have posted before reporting " + code);
        }
    }

    private static void settlesOversizedResults() {
        ArcOrchestrator.Job research = new ArcOrchestrator.Job(ArcOrchestrator.Capability.CLOUD_LOOKUP, "Python", true);
        String exact = "a".repeat(8192);
        for (String text : List.of(exact, exact + " end")) {
            Update outcome = new SlackTaskSession(() -> 0, ms -> { throw new AssertionError("The result should end the wait"); })
                    .waitForReply(PEER, ROOT, research.id, 30_000,
                            () -> fullRead(reply(PEER, ROOT, "ARC_RESULT " + research.id + "\n" + text)),
                            body -> new Update(State.COMPLETED, ROOT, body), update -> {}, () -> false, research);
            check(outcome.state == State.COMPLETED && outcome.detail.length() == 8192, "Free text stays within the result limit");
            check(text.equals(exact) ? outcome.detail.equals(text) : outcome.detail.endsWith("[Result truncated]"),
                    "Only an oversized result is labelled truncated");
        }
        ArcOrchestrator.Job specs = new ArcOrchestrator.Job(ArcOrchestrator.Capability.LAPTOP_SPECS, "");
        Update valid = new SlackTaskSession(() -> 0, ms -> { throw new AssertionError(); })
                .waitForReply(PEER, ROOT, specs.id, 30_000,
                        () -> fullRead(reply(PEER, ROOT, "ARC_RESULT " + specs.id + "\n{\"gpu\":\"AT&amp;T &amp;lt; &lt; &gt;\"}")),
                        body -> new Update(State.COMPLETED, ROOT, body), update -> {}, () -> false, specs);
        check(valid.detail.equals("{\"gpu\":\"AT&T &lt; < >\"}"), "Structured results get exactly one decode before verification");
        Update invalid = new SlackTaskSession(() -> 0, ms -> { throw new AssertionError("Oversized evidence is not a timeout"); })
                .waitForReply(PEER, ROOT, specs.id, 30_000, () -> fullRead(reply(PEER, ROOT, "ARC_RESULT " + specs.id + "\n"
                                + "{\"status\":\"laptop_specs\",\"cpu\":\"CPU\",\"gpu\":\"GPU\",\"ram_gib\":16,\"extra\":\"" + exact + "\"}")),
                        body -> {
                            check(body.isEmpty(), "Never verify oversized structured evidence, even if JSON could parse it");
                            return Update.problem(State.FAILED, ROOT, "Unverified observation", Cause.INVALID_RESULT);
                        }, update -> {}, () -> false, specs);
        check(invalid.cause == Cause.INVALID_RESULT, "Use the verifier's normal failure status");
    }

    private static void saysWhatBlockedTheAgent() {
        String unknown = "The agent reported that it could not complete the task", said = unknown + ": ";
        // Hermes sent this on Dec 24, and Arc only said that the task could not be completed.
        String window = "Calculator is running, but the desktop tool did not detect an existing window to move. No changes were made.";
        String json = "{\"status\":\"blocked\",\"placements\":[],\"reason\":\"" + window + "\"}";
        check((said + window).equals(blocker(json)), "Take the reason out of a structured reply");
        check((said + window).equals(blocker("```json\n" + json + "\n```")), "Fences do not hide the reason");
        check((said + "\"Files\" & C:/tmp are gone").equals(blocker("{\"reason\": \"\\\"Files\\\" &amp; C:\\/tmp\\nare gone\"}")),
                "Read escaped characters");
        check((said + "Can\u2019t open C:\\new\\reports").equals(blocker("{\"reason\":\"Can\\u2019t open C:\\\\new\\\\reports\"}")),
                "Keep the backslashes of a path");
        check((said + "`Calculator` is not running.").equals(blocker("`Calculator` is not running.")), "A quoted name is no fence");
        check((said + "```Calculator``` is not running.").equals(blocker("```Calculator``` is not running.")), "Nor in triple backticks");
        check((said + "```No window```").equals(blocker("```No window```")), "Keep a reason that is all in backticks");
        for (String named : List.of("```{project_id}``` is missing.", "{project_id} is missing.")) {
            check((said + named).equals(blocker(named)), "A name in braces is no structured reply");
        }
        check((said + "The parser rejects ``` in titles.").equals(blocker("```\nThe parser rejects ``` in titles.\n```")), "Take off only the fence");
        for (String fence : List.of("```\n", "```text\n", "```\r\n\n")) {
            check((said + "Gmail is off. Turn it on.").equals(blocker(fence + "Gmail is off.\n```\nTurn it on.")), "Read a fenced reason");
        }
        check((said + "Gmail is not connected.").equals(blocker("Gmail is\nnot connected.")), "Keep a plain reason on one line");
        for (String none : List.of("", "{\"status\":\"unable_to_verify\",\"app\":\"Calculator\"}",
                "```json\n{\"status\":\"blocked\"}\n```", "```{\"status\":\"blocked\"}```", "```\n```", "x".repeat(600))) {
            check((unknown + ".").equals(blocker(none)), "Without a readable reason, say only that it was blocked");
        }
        String cut = blocker("word ".repeat(98) + "https://example.com/a/long/path and more");
        check(cut.endsWith("word…") && cut.length() <= said.length() + 501, "Shorten a long reason without cutting a link");
    }

    private static String blocker(String body) {
        AtomicLong ticks = new AtomicLong();
        Update blocked = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 30_000,
                () -> fullRead(reply(PEER, ROOT, "ARC_BLOCKED " + ID + "\n" + body)),
                result -> { throw new AssertionError("A blocker is not a result"); }, update -> {}, () -> false);
        check(blocked.state == State.BLOCKED && blocked.cause == Cause.AGENT_BLOCKED && !blocked.needsClarification,
                "A reason does not change what a blocker means");
        return blocked.detail;
    }

    private static void dropsLinksThatCrossTheResultLimit() {
        String domain = "https://example.com";
        String rest = ".au/report";
        String marker = "\n\n[Result truncated]";
        for (String[] cut : new String[][]{
                {domain, rest}, {"<" + domain, rest + ">"}, {"<" + domain, rest + "|Full report>"},
                {"<" + domain + rest + "|Full", " report>"},
                {"&lt;" + domain + rest + "|Full", " report&gt;"},
                {"[Report](" + domain + rest + "?q=[one", ",two])"}}) {
            String prefix = "a".repeat(8192 - marker.length() - cut[0].length() - 1) + " ";
            String text = prefix + cut[0] + cut[1] + " " + "a".repeat(100);
            Update outcome = new SlackTaskSession(() -> 0, ms -> { throw new AssertionError(); })
                    .waitForReply(PEER, ROOT, ID, 30_000, () -> fullRead(reply(PEER, ROOT, "ARC_RESULT " + ID + "\n" + text)),
                            body -> new Update(State.COMPLETED, ROOT, body), update -> {}, () -> false);
            check(outcome.detail.equals(prefix + (cut[0].startsWith("[Report](") ? "[Report](" : "") + marker),
                    "Truncation must back up to before the cut URL or Slack link");
            check(ArcReplyFormat.parse(outcome.detail).styles.stream().noneMatch(style -> "link".equals(style.kind)),
                    "No shortened URL may become clickable");
        }
    }

    private static SlackTaskSession.Reply reply(String user, String root, String text) {
        return new SlackTaskSession.Reply(user, root, "1796475130.123456", text);
    }

    private static ReplyBatch fullRead(SlackTaskSession.Reply... replies) {
        return new ReplyBatch(List.of(replies), true, 0);
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
