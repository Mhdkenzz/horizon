package dev.horizon.voice;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;

import static dev.horizon.voice.ArcOrchestrator.Capability;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** Dependency-free host tests; no live providers, credentials, or device. */
public final class ArcOrchestratorTest {
    public static void main(String[] args) {
        greetingStaysLocal();
        ordinaryPromptIsDirect();
        correctionRequiresExactLayout();
        mixedRequestDoesNotLoseAResult();
        cancellationBlocksRemainingDispatch();
        timeoutDoesNotBecomeSuccess();
        mailWritesNeverDispatch();
        ambiguousMixedPromptNeverLeavesThePhone();
        oneDesktopRunForOneLayout();
        contradictoryCoordinatesNeverDispatch();
        borisCalendarIsNotAMailJob();
        borisCanLookUpThingsBeyondMail();
        calendarWritesNeverDispatch();
        publicSearchUsesArcFirst();
        windowWithCloudAppNameStaysDesktop();
        missingBorisDoesNotClaimAccountAccess();
        computerTasksAreNotJustWindowMoves();
        cloudWorkAndAdviceAreNotDesktopActions();
        learnsAnExplicitShortcutWithoutDispatchingIt();
        learningCannotExpandPermissionsOrFollowSubstringMatches();
        repeatsClarificationInsteadOfRepeatingTheRemoteMistake();
        voiceCanTeachAShortcut();
        ambiguousAppOpenAsksForTheDevice();
        coordinatesBothSpecialistsWithoutNamingThem();
        leavesPrivateLookupOutOfPublicHandoff();
        dependentHandoffRequiresSeparateRequests();
        unsupportedUsageAlertIsNotAWebQuestion();
        System.out.println("Arc: 27 host tests passed");
    }

    private static void unsupportedUsageAlertIsNotAWebQuestion() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Tell me when codex usage hits 30 % used");
        check(plan.jobs.isEmpty() && plan.lookupFallback == null && plan.reply != null
                && plan.reply.contains("can't monitor"), "Say no alert was set instead of researching thresholds");
        check(ArcOrchestrator.plan("When does Codex usage reset?").reply == null,
                "A question about usage is still a chat request");
    }

    private static void coordinatesBothSpecialistsWithoutNamingThem() {
        ArcOrchestrator.Plan plan = ArcDelegationSkills.plan(
                "What's open on my laptop? Also, look up the current weather in Chicago",
                new ArcDelegationSkills.Lessons());
        check(plan.jobs.size() == 2, "One request should create both a Hermes task and a Boris task");
        check(plan.jobs.get(0).capability == Capability.DESKTOP_STATUS && plan.jobs.get(1).publicLookup,
                "Route computer inspection to Hermes and the public lookup to Boris");
        String result = ArcOrchestrator.execute(plan, (job, notify, stop) -> {
            if (job.capability.desktop()) {
                check(!job.request.contains("Chicago"), "Hermes gets only the desktop request");
                return Update.of(State.TIMED_OUT, "No result within the deadline.");
            }
            check(!job.request.contains("laptop"), "Boris gets only the lookup");
            return Update.of(State.COMPLETED, "Public forecast found.");
        }, (job, update) -> { }, () -> false);
        check(result.contains("Hermes") && result.contains("No result within the deadline")
                        && result.contains("Boris") && result.contains("Public forecast found"),
                "Arc reports each outcome, even if the first specialist times out");
    }

    private static void leavesPrivateLookupOutOfPublicHandoff() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan(
                "What's open on my laptop and look up my reservation online");
        check(plan.privateTurn && plan.jobs.stream().noneMatch(job -> job.publicLookup),
                "A mixed request never turns a private lookup into a public Slack handoff");
    }

    private static void dependentHandoffRequiresSeparateRequests() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan(
                "What's open on my laptop and then look up the first app online");
        check(plan.jobs.isEmpty() && plan.reply != null && plan.privateTurn,
                "Do not dispatch an inter-agent dependency the coordinator cannot resolve");
    }

    private static void greetingStaysLocal() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Hey, what's up?");
        check(plan.jobs.isEmpty() && plan.reply != null, "A greeting needs no delegate or network");
    }

    private static void ordinaryPromptIsDirect() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("How does a secondary monitor work?");
        check(plan.jobs.isEmpty() && plan.reply == null && !plan.privateTurn, "Informational questions must not move windows");
    }

    private static void correctionRequiresExactLayout() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Actually, restore Cloudroom and move it to the monitor without fullscreen");
        check(plan.jobs.isEmpty() && plan.reply.contains("named display"), "Never repeat the old fullscreen layout");
        ArcOrchestrator.Plan explicit = ArcOrchestrator.plan("Move Cloudroom to HDMI-1 in windowed mode");
        check(explicit.jobs.size() == 1 && explicit.jobs.get(0).capability == Capability.WINDOWS, "A restated layout can dispatch");
    }

    private static void mixedRequestDoesNotLoseAResult() {
        ArcOrchestrator.Plan plan = mixedPlan();
        List<State> events = new ArrayList<>();
        HashSet<String> terminalIds = new HashSet<>();
        String answer = ArcOrchestrator.execute(plan, (job, notify, stop) -> {
            if (job.capability != Capability.WINDOWS) return ArcOrchestrator.mailboxBlocked(job);
            check(!job.request.contains("Gmail") && !job.request.contains("Outlook"), "Never send the mail clause to Hermes");
            notify.accept(new Update(State.ACCEPTED, "run_fixture", ""));
            notify.accept(new Update(State.RUNNING, "run_fixture", ""));
            return new Update(State.COMPLETED, "run_fixture", "Cloudroom is on HDMI-1.");
        }, (job, update) -> {
            events.add(update.state);
            if (update.terminal()) terminalIds.add(job.id);
        }, () -> false);
        check(events.equals(Arrays.asList(State.ACCEPTED, State.RUNNING, State.COMPLETED, State.BLOCKED, State.BLOCKED)),
                "Each delegate has independent state and only Hermes acknowledged");
        check(terminalIds.size() == 3 && plan.privateTurn, "Tasks must be correlated separately and kept out of chat-model history");
        check(answer.contains("Cloudroom is on HDMI-1") && answer.contains("Gmail wasn't checked")
                && answer.contains("Outlook wasn't checked"), "Keep the verified part and report each missing mailbox");
    }

    private static void cancellationBlocksRemainingDispatch() {
        AtomicBoolean cancel = new AtomicBoolean();
        String answer = ArcOrchestrator.execute(mixedPlan(), (job, notify, stop) -> {
            check(job.capability == Capability.WINDOWS, "Queued jobs must not dispatch after cancellation");
            cancel.set(true);
            return Update.of(State.CANCELLED, "Stopped by Hermes.");
        }, (job, update) -> check(update.state == State.CANCELLED, "Report cancellation distinctly"), cancel::get);
        check(answer.contains("Stopped by Hermes") && answer.contains("Cancelled before dispatch"), "Report the real stop outcome");
    }

    private static void timeoutDoesNotBecomeSuccess() {
        List<State> terminal = new ArrayList<>();
        ArcOrchestrator.execute(mixedPlan(), (job, progress, stop) -> job.capability == Capability.WINDOWS
                        ? Update.of(State.TIMED_OUT, "Unable to confirm stop.") : ArcOrchestrator.mailboxBlocked(job),
                (job, update) -> terminal.add(update.state), () -> false);
        check(terminal.equals(Arrays.asList(State.TIMED_OUT, State.BLOCKED, State.BLOCKED)), "Timeout isn't completion");
    }

    private static void mailWritesNeverDispatch() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Check Outlook and mark emails as read");
        check(plan.jobs.isEmpty() && plan.reply.contains("won't send or change"), "Do not dispatch mail mutations");
    }

    private static void ambiguousMixedPromptNeverLeavesThePhone() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Move Cloudroom to HDMI-1, check Outlook");
        check(plan.jobs.isEmpty() && plan.privateTurn, "Do not send a mixed, unparsed request to Hermes or OpenRouter");
    }

    private static void oneDesktopRunForOneLayout() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Move Cloudroom to HDMI-1 and move ChatGPT to eDP-1");
        check(plan.jobs.size() == 1 && plan.jobs.get(0).request.contains("ChatGPT"), "Verify both windows in one run");
    }

    private static void contradictoryCoordinatesNeverDispatch() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Move Cloudroom to HDMI-1 and move Cloudroom to eDP-1");
        check(plan.jobs.isEmpty() && plan.reply.contains("final layout"), "Conflicting display targets must be clarified before handing off");
    }

    private static ArcOrchestrator.Plan mixedPlan() {
        return ArcOrchestrator.plan("Move Cloudroom to HDMI-1 and check my Gmail and Outlook for urgent mail");
    }

    private static void borisCalendarIsNotAMailJob() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("What's on my Google Calendar tomorrow?");
        check(plan.jobs.size() == 1 && plan.jobs.get(0).capability.name().equals("CALENDAR") && plan.privateTurn,
                "A personal calendar request belongs to Boris, not email or ordinary chat");
        check(plan.jobs.get(0).request.contains("tomorrow"), "Keep the requested timeframe");
    }

    private static void borisCanLookUpThingsBeyondMail() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Ask Boris to look up the launch date of the next mission");
        check(plan.jobs.size() == 1 && plan.jobs.get(0).capability.name().equals("CLOUD_LOOKUP"),
                "An explicit Boris lookup must not route to Gmail or Outlook");
        ArcOrchestrator.Plan drive = ArcOrchestrator.plan("Find the itinerary in my Google Drive");
        check(drive.jobs.size() == 1 && drive.jobs.get(0).capability.name().equals("CLOUD_LOOKUP") && drive.privateTurn,
                "Connected cloud lookups should not go to OpenRouter");
    }

    private static void calendarWritesNeverDispatch() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Ask Boris to delete my Google Calendar event");
        check(plan.jobs.isEmpty() && plan.privateTurn && plan.reply.contains("read-only"),
                "Cloud routing is not blanket permission to modify accounts");
    }

    private static void publicSearchUsesArcFirst() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Look up the current weather in Chicago");
        check(plan.jobs.isEmpty() && plan.reply == null, "Arc should use its own web search first");
        // A fallback is eligible only for an explicit public lookup, not arbitrary chat.
        check(plan.lookupFallback != null && plan.lookupFallback.capability == Capability.CLOUD_LOOKUP && plan.privateTurn,
                "Only the current query is eligible for a Boris fallback");
        check(ArcOrchestrator.plan("Explain gravity").lookupFallback == null, "Ordinary chat is not a cloud job");
    }

    private static void windowWithCloudAppNameStaysDesktop() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Move the Google Calendar window to HDMI-1");
        check(plan.jobs.size() == 1 && plan.jobs.get(0).capability == Capability.WINDOWS,
                "Moving a window is laptop work, regardless of the app name");
    }

    private static void missingBorisDoesNotClaimAccountAccess() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Check my Google Calendar and check Outlook");
        String reply = ArcOrchestrator.execute(plan, (job, notify, stop) -> ArcOrchestrator.borisBlocked(job),
                (job, update) -> check(update.state == State.BLOCKED, "Missing Boris must not be acknowledged"), () -> false);
        check(reply.contains("didn't check your calendar") && reply.contains("Outlook wasn't checked"),
                "Keep calendar and mailbox blockers separate");
    }

    private static void computerTasksAreNotJustWindowMoves() {
        check(ArcOrchestrator.plan("Open Calculator on my laptop").jobs.get(0).capability.name().equals("DESKTOP_APP"),
                "Opening a named installed app is a Hermes capability");
        check(ArcOrchestrator.plan("What's open on my laptop?").jobs.get(0).capability.name().equals("DESKTOP_STATUS"),
                "An observation about the actual computer is a Hermes capability");
        check(ArcOrchestrator.plan("Find the report on my laptop").jobs.get(0).capability.name().equals("DESKTOP_OTHER"),
                "A local file request belongs to Hermes even when this connection does not support it");
    }

    private static void cloudWorkAndAdviceAreNotDesktopActions() {
        check(ArcOrchestrator.plan("How do I open Calculator on my laptop?").jobs.isEmpty(),
                "Asking how to do something does not authorize a computer action");
        check(ArcOrchestrator.plan("Check my calendar on my laptop").jobs.get(0).capability == Capability.CALENDAR,
                "Calendar lookup needs an authorized cloud account, not desktop browser access");
    }

    private static void learnsAnExplicitShortcutWithoutDispatchingIt() {
        ArcDelegationSkills.Lessons lessons = new ArcDelegationSkills.Lessons();
        ArcOrchestrator.Plan teaching = ArcDelegationSkills.plan(
                "Remember: \"focus setup\" means \"Open Calculator on my laptop\"", lessons);
        check(teaching.jobs.isEmpty() && teaching.reply.contains("remember"), "Teaching a shortcut must not run it");
        ArcDelegationSkills.Lessons restored = ArcDelegationSkills.Lessons.restore(lessons.snapshot());
        ArcOrchestrator.Plan next = ArcDelegationSkills.plan("Focus setup!", restored);
        check(next.jobs.size() == 1 && next.jobs.get(0).capability.name().equals("DESKTOP_APP"),
                "A confirmed shortcut survives service recreation and improves the next decision");
    }

    private static void learningCannotExpandPermissionsOrFollowSubstringMatches() {
        ArcDelegationSkills.Lessons lessons = new ArcDelegationSkills.Lessons();
        ArcDelegationSkills.plan("Remember: \"focus setup\" means \"Open Calculator on my laptop\"", lessons);
        ArcDelegationSkills.plan("Remember: \"focus setup\" means \"Delete my Google Calendar event\"", lessons);
        check(ArcDelegationSkills.plan("focus setup", lessons).jobs.get(0).request.contains("Calculator"),
                "A prohibited operation cannot replace a working shortcut");
        check(ArcDelegationSkills.plan("Don't run focus setup", lessons).jobs.isEmpty(), "A substring is not consent");
        ArcDelegationSkills.plan("Forget delegation shortcuts", lessons);
        check(ArcDelegationSkills.plan("focus setup", lessons).jobs.isEmpty(), "The user can clear learned shortcuts");
    }

    private static void repeatsClarificationInsteadOfRepeatingTheRemoteMistake() {
        ArcDelegationSkills.Lessons lessons = new ArcDelegationSkills.Lessons();
        String request = "Open Calculator on my laptop";
        ArcOrchestrator.Job job = ArcDelegationSkills.plan(request, lessons).jobs.get(0);
        lessons.observe(job, Update.of(State.BLOCKED, "Not configured"));
        check(ArcDelegationSkills.plan(request, lessons).jobs.size() == 1, "Connection blockers are not routing lessons");
        lessons.observe(job, Update.clarification("run_fixture", "More detail needed"));
        ArcOrchestrator.Plan next = ArcDelegationSkills.plan(request, ArcDelegationSkills.Lessons.restore(lessons.snapshot()));
        check(next.jobs.isEmpty() && next.reply.contains("more detail"), "Don't replay an ambiguous handoff unchanged");
        check(ArcDelegationSkills.plan("Open GNOME Calculator on my laptop", lessons).jobs.size() == 1,
                "A new explicit request can still be considered");
    }

    private static void voiceCanTeachAShortcut() {
        ArcDelegationSkills.Lessons lessons = new ArcDelegationSkills.Lessons();
        ArcOrchestrator.Plan teaching = ArcDelegationSkills.plan(
                "Remember that work setup means open Notes on my laptop", lessons);
        check(teaching.jobs.isEmpty() && teaching.reply.contains("remember"), "Voice teaching doesn't require punctuation");
        check(ArcDelegationSkills.plan("work setup", lessons).jobs.size() == 1, "Teach a reusable exact phrase");
    }

    private static void ambiguousAppOpenAsksForTheDevice() {
        ArcOrchestrator.Plan plan = ArcOrchestrator.plan("Open Calculator");
        check(plan.jobs.isEmpty() && plan.reply != null && plan.reply.contains("laptop"), "Don't assume a device for an app launch");
        check(ArcOrchestrator.plan("Open Google Calendar on my laptop").jobs.get(0).capability == Capability.DESKTOP_APP,
                "An explicit request to launch an app on the laptop is not a calendar lookup");
        check(ArcOrchestrator.plan("Open the terminal on my laptop").jobs.get(0).capability == Capability.DESKTOP_OTHER,
                "Do not treat a terminal request as an approved app launch");
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
