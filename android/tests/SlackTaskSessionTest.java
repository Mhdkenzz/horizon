package dev.horizon.voice;

import java.util.ArrayList;
import java.util.List;
import java.util.Arrays;
import java.util.concurrent.atomic.AtomicLong;

import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

public final class SlackTaskSessionTest {
    private static final String PEER = "U12345678";
    private static final String ROOT = "1796475127.026169";
    private static final String ID = "8d95dd07-1845-4016-b6fe-71437fb14612";

    public static void main(String[] args) {
        AtomicLong ticks = new AtomicLong();
        List<State> progress = new ArrayList<>();
        Update result = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 30_000,
                () -> Arrays.asList(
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
                () -> Arrays.asList(reply(PEER, ROOT, "Boris here. I got your message directly from the Arc bot.")),
                body -> { throw new AssertionError("Receipt is not a result"); }, update -> progress.add(update.state), () -> false);
        check(timeout.state == State.TIMED_OUT && timeout.detail.contains("replied in Slack"),
                "Report the real reply even when it doesn't finish the task");
        check(progress.size() == 1 && !progress.contains(State.ACCEPTED), "Receipt is progress, not acceptance");

        ArcOrchestrator.Job chicago = ArcOrchestrator.plan("Ask Boris to look up the population of Chicago").jobs.get(0);
        String answer = "Chicago's population is 2,721,308 (2024 estimate).";
        ticks.set(0);
        Update lookup = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, chicago.id, 30_000,
                () -> Arrays.asList(
                        reply("U99999999", ROOT, answer),
                        reply(PEER, "1796475111.000000", answer),
                        reply(PEER, "", answer),
                        reply(PEER, ROOT, "The population of Boston is 675,647."),
                        reply(PEER, ROOT, "I'll look up the population of Chicago. Task ID " + chicago.id),
                        reply(PEER, ROOT, "I couldn't verify Chicago's population. An old source says 2,000,000."),
                        reply(PEER, ROOT, "```\nARC_RESULT wrong-task\n" + answer + "\n```"),
                        reply(PEER, ROOT, ticks.get() == 0 ? "Boris here. I got your message." : answer)),
                body -> new Update(State.COMPLETED, ROOT, body), update -> {}, () -> false, chicago);
        check(lookup.state == State.COMPLETED && answer.equals(lookup.detail) && ticks.get() > 0,
                "Only a plain population answer for the requested city from the expected agent and thread finishes the lookup");

        ticks.set(0);
        Update flattened = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, chicago.id, 1,
                () -> Arrays.asList(reply(PEER, ROOT, "ARC_RESULT " + chicago.id + "0 Wrong task"),
                        reply(PEER, ROOT, "ARC_RESULT " + chicago.id + " " + answer)),
                body -> new Update(State.COMPLETED, ROOT, body), update -> {}, () -> false, chicago);
        check(flattened.state == State.COMPLETED && answer.equals(flattened.detail),
                "Accept Slack's flattened result only with the exact task ID and a nonempty body");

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
        check(SlackTaskSession.sent(status, ROOT).detail.equals(
                "I messaged Hermes in Slack to check whether Calculator is open. I’m waiting for a reply."),
                "Say what was sent without claiming the agent accepted");
        check("Hermes replied: Calculator is open.".equals(ArcOrchestrator.report(status,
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

    private static SlackTaskSession.Reply reply(String user, String root, String text) {
        return new SlackTaskSession.Reply(user, root, "1796475130.123456", text);
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
