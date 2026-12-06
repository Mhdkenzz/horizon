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
                        reply(PEER, ROOT, "Done, I think"),
                        reply(PEER, "", ticks.get() == 0 ? "ARC_ACCEPTED " + ID : "ARC_RESULT " + ID + "\nObserved")),
                body -> new Update(State.COMPLETED, ROOT, body), update -> progress.add(update.state), () -> false);
        check(result.state == State.COMPLETED && "Observed".equals(result.detail), "Only a correlated final reply counts");
        check(progress.equals(Arrays.asList(State.ACCEPTED)), "Only a correlated acknowledgment marks acceptance");

        ticks.set(0);
        Update timeout = new SlackTaskSession(ticks::get, ticks::addAndGet).waitForReply(PEER, ROOT, ID, 1,
                () -> Arrays.asList(reply(PEER, ROOT, "I'm on it")), body -> { throw new AssertionError(); },
                update -> { throw new AssertionError(); }, () -> false);
        check(timeout.state == State.TIMED_OUT && timeout.detail.contains("not confirmed"), "A Slack post or informal reply is not acceptance");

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
                "Never send desktop inventories to a workspace-wide channel");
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
