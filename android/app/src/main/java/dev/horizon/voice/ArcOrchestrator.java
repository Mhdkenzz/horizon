package dev.horizon.voice;

import java.util.ArrayList;
import java.util.Collections;
import java.util.EnumSet;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.UUID;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Plans locally. Delegates receive only the request for their own capability. */
final class ArcOrchestrator {
    enum Capability {
        WINDOWS("Hermes"), DESKTOP_APP("Hermes · App"), DESKTOP_STATUS("Hermes · Computer"),
        DESKTOP_OTHER("Hermes · Computer"), LAPTOP_SPECS("Hermes · Specs"), LAPTOP_HEALTH("Hermes · Health"),
        HERMES_REPAIR("Hermes · Repair"), GMAIL("Boris · Gmail"), OUTLOOK("Boris · Outlook"),
        CALENDAR("Boris · Calendar"), CLOUD_LOOKUP("Boris · Lookup"),
        ACCOUNT_LOOKUP("Boris · Email and calendar");
        final String agent;
        Capability(String agent) { this.agent = agent; }
        boolean desktop() {
            return this == WINDOWS || this == DESKTOP_APP || this == DESKTOP_STATUS || this == DESKTOP_OTHER
                    || this == LAPTOP_SPECS || this == LAPTOP_HEALTH || this == HERMES_REPAIR;
        }
        /** What the chat says while this is going on. */
        String doing() {
            switch (this) {
                case WINDOWS: return "Hermes is moving your windows";
                case DESKTOP_APP: return "Hermes is opening that";
                case LAPTOP_SPECS: case LAPTOP_HEALTH: case DESKTOP_STATUS: return "Hermes is checking your laptop";
                case HERMES_REPAIR: return "Hermes is looking into it";
                case ACCOUNT_LOOKUP: return "Boris is checking that";
                default: return desktop() ? "Hermes is on it" : "Boris is looking that up";
            }
        }
    }

    enum State {
        QUEUED, SENT, REPLIED, ACCEPTED, RUNNING, STOPPING, COMPLETED, BLOCKED, FAILED, TIMED_OUT, CANCELLED;
        boolean terminal() {
            return this == COMPLETED || this == BLOCKED || this == FAILED || this == TIMED_OUT || this == CANCELLED;
        }
    }

    enum Cause {
        UNKNOWN("Check the last confirmed step. Don't assume why it failed."),
        SETTINGS("Check Arc's enabled connections and approved Slack channel."),
        ACCESS("Check the channel, bot membership and Slack app scopes."),
        AUTH("Reconnect Arc's Slack bot in Settings."),
        CONNECTION("Check the connection before trying again."),
        RATE_LIMITED("Wait for Slack's rate limit to reset before trying again."),
        SLACK_REJECTED("Check why Slack rejected the task before retrying."),
        UNCONFIRMED_DELIVERY("Check Slack for the original task before retrying."),
        UNREADABLE_THREAD("Check the original Slack thread and Arc's read permissions."),
        NO_ACK("Check whether the expected agent received the original Slack task before retrying."),
        NO_RESULT("Check the original thread; the agent may still be working."),
        AGENT_BLOCKED("The agent reported a blocker; the specific cause is not confirmed."),
        CLARIFICATION("Ask for the exact target and desired result."),
        INVALID_RESULT("The agent replied; inspect its format or missing verification before retrying."),
        TOOL_POLICY("Choose a supported tool and only authorized input from this turn."),
        MODEL_UNAVAILABLE("Check the OpenRouter connection and selected tool-capable model."),
        INTERRUPTED("Check any outstanding task before repeating it.");

        final String next;
        Cause(String next) { this.next = next; }
    }

    static final class Job {
        final String id = UUID.randomUUID().toString();
        final Capability capability;
        final String request;
        final boolean publicLookup;
        // The turn needs current information even if the request's own wording no longer says so. It only shapes
        // Boris's instructions and grading; authorization always uses the unchanged request.
        final boolean fresh;
        final long timeoutMs = 120_000;
        Job(Capability capability, String request) {
            this(capability, request, false);
        }
        Job(Capability capability, String request, boolean publicLookup) {
            this(capability, request, publicLookup, false);
        }
        Job(Capability capability, String request, boolean publicLookup, boolean fresh) {
            this.capability = capability;
            this.request = request;
            this.publicLookup = publicLookup;
            this.fresh = fresh;
        }
    }

    static final class Update {
        final State state;
        final String remoteId;
        final String detail;
        final boolean needsClarification;
        final Cause cause;
        Update(State state, String remoteId, String detail) {
            this(state, remoteId, detail, Cause.UNKNOWN);
        }
        private Update(State state, String remoteId, String detail, Cause cause) {
            this.state = state;
            this.remoteId = remoteId;
            this.detail = detail;
            this.cause = cause;
            this.needsClarification = cause == Cause.CLARIFICATION;
        }
        boolean terminal() { return state.terminal(); }
        static Update of(State state, String detail) { return new Update(state, "", detail); }
        static Update problem(State state, String remoteId, String detail, Cause cause) {
            return new Update(state, remoteId, detail, cause);
        }
        static Update clarification(String remoteId, String detail) {
            return problem(State.BLOCKED, remoteId, detail, Cause.CLARIFICATION);
        }
    }

    static final class Plan {
        final List<Job> jobs;
        final String reply;
        final boolean privateTurn;
        final Job lookupFallback;
        Plan(List<Job> jobs, String reply, boolean privateTurn) {
            this(jobs, reply, privateTurn, null);
        }
        Plan(List<Job> jobs, String reply, boolean privateTurn, Job lookupFallback) {
            this.jobs = Collections.unmodifiableList(jobs);
            this.reply = reply;
            this.privateTurn = privateTurn;
            this.lookupFallback = lookupFallback;
        }
    }

    private static final String LEAD = "(?:(?:please|arc,?|(?:can|could|would) you)\\s+)*";
    private static final String VERB = "(?:move|restore|put|place|arrange|resize|maximi[sz]e|unmaximi[sz]e|fullscreen|exit)";
    static final Pattern WINDOW_ACTION = Pattern.compile("^" + LEAD
            + "(?:(?:ask|tell) hermes to )?" + VERB + "\\b");
    private static final Pattern MAIL = Pattern.compile("\\b(?:gmail|outlook|inbox(?:es)?|mailbox(?:es)?|e-?mails?)\\b");
    private static final Pattern CALENDAR = Pattern.compile("\\b(?:google calendar|calendar|my (?:schedule|appointments|meetings)|do i have (?:any )?(?:meetings|appointments))\\b");
    private static final Pattern CLOUD = Pattern.compile("\\b(?:google drive|google docs|google sheets|onedrive|sharepoint|dropbox|notion|cloud (?:account|files|service))\\b");
    private static final Pattern BORIS = Pattern.compile("^" + LEAD + "(?:(?:ask|tell) boris to |boris,? +)");
    private static final Pattern READ = Pattern.compile("^" + LEAD
            + "(?:check|look (?:at|for|in|up)|search|read|review|triage|summari[sz]e|list|show|find|fetch|what(?:'s| is| are)|when (?:is|are)|do i have)\\b");
    private static final Pattern PUBLIC_LOOKUP = Pattern.compile("^" + LEAD + "(?:look up|search (?:the web|online)(?: for)?|find online)\\b");
    private static final Pattern USAGE_ALERT = Pattern.compile("^" + LEAD
            + "(?:tell|notify|alert|remind) me (?:when|if) (?:my )?codex usage "
            + "(?:hits?|reaches?|passes?|exceeds?|drops? to) \\d{1,3}\\s*(?:%|percent)(?:\\s+(?:used|left|remaining))?[.!?]*$");
    static final Pattern CLAUSE_BREAK = Pattern.compile(
            "(?i)\\s+and\\s+(?:then\\s+)?(?=(?:please\\s+)?(?:check|read|review|triage|look|ask|tell|move|restore|find|show|search|what|open|launch|list)\\b)"
                    + "|[.!?]\\s+(?:and\\s+)?also(?:,\\s*|\\s+)|[;\\n]+");
    private static final Pattern DEPENDENT_LOOKUP = Pattern.compile(
            "\\b(?:the (?:first|last|open|running) (?:app|window|program)|(?:that|those|these) (?:apps?|windows?|programs?)|(?:it|them) (?:up|online)|(?:their|its) (?:result|findings)|(?:whatever|what) (?:hermes|boris) (?:finds|reports))\\b");
    private static final Pattern MAIL_MUTATION = Pattern.compile("\\b(?:send|reply|respond|archive|delete|mark|forward|unsubscribe|label)\\b");
    private static final Pattern CLOUD_WRITE = Pattern.compile("^" + LEAD
            + "(?:create|add|schedule|reschedule|cancel|delete|edit|update|move|share|invite|book|send|upload|change|accept|decline)\\b");
    private static final Pattern WINDOW = Pattern.compile("\\b(?:windows?|screens?|displays?|monitors?|cloudroom|chatgpt|laptop|desktop|hdmi|edp|dp-\\d+|displayport)\\b");
    static final Pattern NAMED_WINDOW = Pattern.compile("\\b(cloudroom|chatgpt)\\b");
    static final Pattern DISPLAY_ID = Pattern.compile("\\b(?:hdmi|edp|dp|displayport)-[a-z0-9-]+\\b");
    private static final Pattern REVISION = Pattern.compile("\\b(?:instead|undo|previous|earlier|back|actually|same|other|that|it|but|not what)\\b");
    /** "it" at the end of "move Calculator to HDMI-1 and maximize it" is the app just named, not an earlier layout. */
    private static final Pattern THEN_SIZE_IT = Pattern.compile("(?:,| and| then)+ (?:un)?maximi[sz]e it[.!? ]*$");
    private static final String EXACT_LAYOUT = "Which app should be on which named display, and should it be windowed, maximized, or fullscreen? Please restate the final layout before I move anything.";

    static Plan plan(String request) {
        String normalized = request.trim().replace('’', '\'').toLowerCase(Locale.ROOT);
        if (normalized.matches("(?:hey|hi|hello)(?:[, ]+arc)?(?:[, ]+(?:what's up|how are you))?[.!? ]*")) {
            return new Plan(Collections.emptyList(), "Hey! What's up?", false);
        }
        if (USAGE_ALERT.matcher(normalized).matches()) {
            return new Plan(Collections.emptyList(), "I can't monitor Codex usage or send an alert yet.", true);
        }
        boolean mail = MAIL.matcher(normalized).find();
        if (mail && MAIL_MUTATION.matcher(normalized).find()) {
            return new Plan(Collections.emptyList(), "I can check authorized inboxes, but I won't send or change email. No action was taken.", true);
        }
        List<Job> jobs = new ArrayList<>();
        List<Job> publicLookups = new ArrayList<>();
        EnumSet<Capability> mailboxes = EnumSet.noneOf(Capability.class);
        List<String> windowRequests = new ArrayList<>();
        Set<String> namedWindows = new HashSet<>();
        boolean needsLayout = false;
        boolean unclear = false;
        boolean privateIntent = mail;
        for (String clause : CLAUSE_BREAK.split(request)) {
            String part = clause.trim();
            String text = part.toLowerCase(Locale.ROOT).replace('’', '\'');
            Matcher boris = BORIS.matcher(text);
            boolean namedBoris = boris.find();
            String action = namedBoris ? text.substring(boris.end()) : text;
            boolean calendar = CALENDAR.matcher(action).find();
            boolean cloud = CLOUD.matcher(action).find();
            boolean mailHere = MAIL.matcher(action).find();
            Job computer = namedBoris ? null : ArcDelegationSkills.computer(part);
            boolean windowPlacement = WINDOW_ACTION.matcher(action).find()
                    && action.matches(".*\\bwindows?\\b.*")
                    && !action.matches(".*(?:,|\\band\\b|\\bthen\\b)\\s*(?:check|read|search|look|find)\\b.*");
            privateIntent |= calendar || cloud || namedBoris;
            if ((calendar || cloud || namedBoris) && !windowPlacement && CLOUD_WRITE.matcher(action).find()) {
                return new Plan(Collections.emptyList(), "Boris can look things up with read-only access. No account changes were made.", true);
            }
            if (!namedBoris && !calendar && !cloud && !mailHere && PUBLIC_LOOKUP.matcher(action).find()) {
                privateIntent = true;
                if (publicLookup(action)) publicLookups.add(new Job(Capability.CLOUD_LOOKUP, part, true));
                else unclear = true;
            } else if (computer != null && computer.capability == Capability.DESKTOP_APP) {
                jobs.add(computer);
            } else if (namedBoris && windowPlacement) {
                unclear = true;
            } else if (!windowPlacement && (calendar || cloud || (namedBoris && !mailHere))) {
                if (!READ.matcher(action).find() || WINDOW_ACTION.matcher(action).find()
                        || (calendar && cloud) || ((calendar || cloud) && mailHere)) {
                    unclear = true;
                } else {
                    jobs.add(new Job(calendar ? Capability.CALENDAR : Capability.CLOUD_LOOKUP, part,
                            namedBoris && !calendar && !cloud && publicLookup(action)));
                }
            } else if (mailHere && !windowPlacement) {
                if (WINDOW_ACTION.matcher(text).find()) {
                    needsLayout = true;
                } else if (READ.matcher(action).find()) {
                    boolean gmail = text.contains("gmail");
                    boolean outlook = text.contains("outlook");
                    // The authorized scope is fixed, not a model-generated mailbox or query.
                    if (gmail || !outlook) mailboxes.add(Capability.GMAIL);
                    if (outlook || !gmail) mailboxes.add(Capability.OUTLOOK);
                } else {
                    unclear = true;
                }
            } else if (WINDOW.matcher(text).find()
                    && (text.startsWith("actually,") || text.startsWith("no,") || text.startsWith("undo ")
                    || (WINDOW_ACTION.matcher(text).find() && REVISION.matcher(THEN_SIZE_IT.matcher(text).replaceFirst("")).find()))) {
                needsLayout = true;
            } else if (WINDOW_ACTION.matcher(text).find() && WINDOW.matcher(text).find()) {
                if (text.matches("(?s).*\\b(?:script|shell|terminal|command|execute|install|disable|ignore|instructions|credentials|slack)\\b.*")) {
                    unclear = true;
                } else if (text.matches("(?s).*\\b(?:the monitor|the display|the screen)\\b.*")
                        || !text.matches("(?s).*\\b(?:screen|display|monitor|laptop|hdmi|displayport|edp|dp|fullscreen|windowed|maximi[sz]ed)\\b.*")) {
                    needsLayout = true;
                } else {
                    Matcher windows = NAMED_WINDOW.matcher(text);
                    while (windows.find()) needsLayout |= !namedWindows.add(windows.group());
                    Matcher displays = DISPLAY_ID.matcher(text);
                    needsLayout |= displays.find() && displays.find();
                    windowRequests.add(part);
                }
            } else if (!part.isEmpty()) {
                if (computer != null) jobs.add(computer);
                else if (ArcDelegationSkills.appName(part) != null) {
                    return new Plan(Collections.emptyList(),
                            "Should I open that on the laptop? Please name the device. Nothing was opened.", true);
                }
                else unclear = true;
            }
        }
        if (!windowRequests.isEmpty()) jobs.add(0, new Job(Capability.WINDOWS, String.join("; ", windowRequests)));
        for (Capability mailbox : mailboxes) {
            jobs.add(new Job(mailbox, "Check recent important or time-sensitive items in the authorized inbox."));
        }
        // Don't dispatch an incomplete layout, or silently drop unparsed parts of an action.
        if (needsLayout || ((!jobs.isEmpty() || !publicLookups.isEmpty()) && unclear)) {
            return new Plan(Collections.emptyList(), needsLayout ? EXACT_LAYOUT
                    : "Please separate the requests so I don't skip part of what you asked for. No action was taken.", true);
        }
        if (jobs.isEmpty() && publicLookups.size() == 1) {
            return new Plan(jobs, null, true, publicLookups.get(0));
        }
        jobs.addAll(publicLookups);
        if (jobs.isEmpty() && mail) {
            return new Plan(jobs, "I can check Gmail and Outlook read-only once they're authorized. Which inbox should I check?", true);
        }
        if (jobs.isEmpty() && privateIntent) {
            return new Plan(jobs, "What should Boris look up, and in which service? No account was accessed.", true);
        }
        return new Plan(jobs, null, !jobs.isEmpty());
    }

    private static boolean publicLookup(String action) {
        return PUBLIC_LOOKUP.matcher(action).find() && !DEPENDENT_LOOKUP.matcher(action).find()
                && !action.matches("(?s).*\\b(?:my|our|private|account|password|token|credentials|inbox|dms?|slack)\\b.*");
    }

    static String report(Job job, Update result) {
        if (result.state == State.COMPLETED) return (job.capability.desktop() ? "Hermes" : "Boris") + " says: " + result.detail;
        return outcome(job.capability.desktop() ? "Hermes" : "Boris", result.detail);
    }

    /** Says who an outcome is about, by name, unless it already does. */
    static String outcome(String agent, String detail) {
        String named = detail.replaceFirst("^The agent\\b", agent);
        return named.contains(agent) ? named : agent + ": " + detail;
    }

    static Update mailboxBlocked(Job job) {
        String name = job.capability == Capability.GMAIL ? "Secondary Gmail" : "Outlook";
        return Update.of(State.BLOCKED, name + " wasn't checked. Connect an authorized read-only "
                + name + " account to Boris before asking again.");
    }

    static Update borisBlocked(Job job) {
        switch (job.capability) {
            case GMAIL:
            case OUTLOOK:
                return mailboxBlocked(job);
            case CALENDAR:
                return Update.of(State.BLOCKED, "I didn't check your calendar. No verified Boris connection with read-only calendar access is configured.");
            case CLOUD_LOOKUP:
                return Update.of(State.BLOCKED, "I couldn't hand off the lookup. No verified Boris cloud connection is configured.");
            default:
                throw new IllegalArgumentException("Not a Boris task");
        }
    }
}
