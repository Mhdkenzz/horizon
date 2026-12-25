package dev.horizon.voice;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.function.BooleanSupplier;
import java.util.function.Supplier;
import java.util.regex.Pattern;

import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** The model chooses each next step; only the app can authorize and execute it. */
final class ArcHarness {
    enum Tool {
        WEB_LOOKUP("web_lookup", "Look something up on the web, in seconds. Use it for anything recent or that may have changed, such as weather, news, prices, results, opening hours and new versions, for facts you aren't sure of, and when the user asks for a lookup. The request is a short search query that makes sense on its own, with the place or name it is about."),
        BORIS_LOOKUP("boris_lookup", "Ask Boris for public research; request a short query using the user's words. It is slow, so only when the user names Boris or web_lookup just failed."),
        HERMES_SPECS("hermes_specs", "Read laptop CPU, RAM and GPU for compatibility; no request argument. Prefer recent saved specs."),
        HERMES_HEALTH("hermes_health", "Check whether Hermes can reach the laptop and read current temperature; no request argument. Never use cached health."),
        HERMES_REQUEST("hermes_request", "Check/open a named laptop app or move explicitly specified windows. Use the exact relevant clause from the user."),
        ARC_APP("arc_app", ArcAppControl.TOOL);

        final String id, description;
        Tool(String id, String description) { this.id = id; this.description = description; }
        boolean takesRequest() { return this != HERMES_SPECS && this != HERMES_HEALTH; }
        /** Puts the name of whoever did the work on an outcome. What Arc did in its own app needs none. */
        String outcome(String detail) {
            return this == ARC_APP || this == WEB_LOOKUP ? detail : ArcOrchestrator.outcome(this == BORIS_LOOKUP ? "Boris" : "Hermes", detail);
        }
        static Tool named(String id) {
            for (Tool tool : values()) if (tool.id.equals(id)) return tool;
            return null;
        }
    }

    static final class Call {
        final String id, tool, input;
        Call(String id, String tool, String input) { this.id = id; this.tool = tool; this.input = input.trim(); }
    }

    static final class Step {
        final String answer;
        final List<Call> calls;
        private Step(String answer, List<Call> calls) { this.answer = answer; this.calls = calls; }
        static Step answer(String text) { return new Step(text, Collections.emptyList()); }
        static Step call(Call... calls) { return new Step(null, Arrays.asList(calls)); }
    }

    static final class Result {
        final Call call;
        final Tool tool;
        final Update update;
        Result(Call call, Tool tool, Update update) { this.call = call; this.tool = tool; this.update = update; }
    }

    interface Planner {
        Step decide(List<Result> results) throws Exception;
        /** The user added these before the last step was used; that step is dropped and decided again. */
        default void heard(List<String> messages) { }
    }
    interface Executor { Update execute(Tool tool, String input) throws Exception; }
    interface Observer { void result(Result result); }

    static final int MAX_CALLS = 4;
    private static final int MAX_ADDITIONS = 6;
    private static final Pattern PRIVATE = Pattern.compile("(?i)\\b(?:e-?mails?|mails|mailbox(?:es)?|gmail|outlook|inbox(?:es)?|calendar|google (?:drive|docs|sheets)|onedrive|sharepoint|dropbox|notion|dms?|credentials?|passwords?|passcodes?|access tokens?|api keys?|ssh keys?|social security)\\b|\\bmy (?:mail|schedule|meetings|appointments|messages|account|files|documents)\\b|\\bdo i have (?:any |a )?(?:meetings?|appointments?)\\b");
    private static final Pattern ACCOUNT = Pattern.compile("(?i)\\b(?:e-?mails?|mails|mailbox(?:es)?|gmail|outlook|inbox(?:es)?|calendar)\\b|\\bmy (?:mail|schedule|meetings|appointments)\\b|\\bdo i have (?:any |a )?(?:meetings?|appointments?)\\b");
    // Verbs that ask for a change. Later in a sentence they usually describe a message ("did anyone reply").
    private static final Pattern ACCOUNT_CHANGE = Pattern.compile("(?i)(?:^|[.!?;:,]|\\b(?:and|then|also|please|arc|boris to|you|you to|me to)\\b)\\s*(?:(?:please|also|then|just)\\s+)*"
            + "(?:send|reply|respond|answer|draft|write|compose|forward|archive|delete|remove|trash|clear|empty|mark|move|label|star|flag|unsubscribe|create|add|put|book|schedule|reschedule|cancel|invite|accept|decline|rsvp|change|update|edit|rename|share|set up)\\b");
    private static final Pattern QUERY = Pattern.compile("[\\p{L}\\p{N}][\\p{L}\\p{N} .,+()'’?!&#%-]{0,239}");
    // Hyphens end a run, so public model names such as whisper-large-v3-turbo stay searchable.
    private static final Pattern CREDENTIAL_LIKE = Pattern.compile(
            "(?<![\\p{L}\\p{Nd}])(?=\\p{Nd}*\\p{L})(?=\\p{L}*\\p{Nd})[\\p{L}\\p{Nd}]{12,}");
    private static final String WORD_BREAK = "[^\\p{L}\\p{N}]+";
    private static final Pattern QUERY_SPACE = Pattern.compile("[\\s\\p{Z}]+");
    private static final Pattern QUERY_EDGES = Pattern.compile("^" + WORD_BREAK + "|(?<=[\\p{L}\\p{N}+#%])[^\\p{L}\\p{N}+#%]+$");
    private static final Pattern POSSESSIVE = Pattern.compile("['’]s$");
    private static final Pattern LAPTOP = Pattern.compile("(?i)\\b(?:laptop|desktop|computer)\\b");
    private static final Pattern LIVE_STATUS = Pattern.compile("(?i)\\b(?:running|online|awake|powered on|temperature|temps?|overheat\\w*|hot|thermal|health"
            + "|(?:my|the) (?:laptop|desktop|computer)(?:['’]s| is)? (?:doing )?(?:ok|okay|fine|alright))\\b");
    private static final Pattern REPAIR_YES = Pattern.compile("(?i)^(?:(?:yes|yeah|yep|sure)(?:[,.]? (?:please|(?:please )?(?:ask|tell) hermes(?: to fix it)?|go ahead))?|(?:please )?(?:ask|tell) hermes to fix it)[.!]?$");

    // Messages sent in a row are joined by line breaks, which must not split "my appointments".
    static boolean privateRequest(String prompt) { return PRIVATE.matcher(QUERY_SPACE.matcher(prompt).replaceAll(" ")).find(); }

    /** What a request about email or a calendar gets: a read-only job for Boris, or the reason there is none. */
    static ArcOrchestrator.Plan accountPlan(String prompt) {
        String request = QUERY_SPACE.matcher(prompt).replaceAll(" ").trim();
        String refusal = null;
        if (!ACCOUNT.matcher(request).find() || privateRequest(ACCOUNT.matcher(request).replaceAll(" "))) {
            refusal = "I can only check email and calendars, not other private accounts. Nothing was sent.";
        } else if (ACCOUNT_CHANGE.matcher(request).find()) {
            refusal = "I can check your email and calendar, but not send or change anything. Nothing was sent.";
        } else if (LAPTOP.matcher(request).find()) {
            refusal = "Ask me about the laptop and your email separately, so I don't skip part of it. Nothing was sent.";
        } else if (request.length() > 500 || credentialLike(request)) {
            refusal = "That has an email address, password or code in it, or it's too long. Ask again without it. Nothing was sent.";
        }
        return refusal != null ? new ArcOrchestrator.Plan(Collections.emptyList(), refusal, true) : new ArcOrchestrator.Plan(
                Collections.singletonList(new ArcOrchestrator.Job(ArcOrchestrator.Capability.ACCOUNT_LOOKUP, request)), null, true);
    }

    static boolean liveLaptopRequest(String prompt) { return LAPTOP.matcher(prompt).find() && LIVE_STATUS.matcher(prompt).find(); }
    static boolean approvesRepair(String prompt) { return REPAIR_YES.matcher(prompt.trim()).matches(); }

    static boolean repairApproved(String prompt, String thread, String originalBinding, String currentBinding,
                                  long offeredAt, long now) {
        return approvesRepair(prompt) && threadId(thread) && !originalBinding.isEmpty() && originalBinding.equals(currentBinding)
                && offeredAt > 0 && now >= offeredAt && now - offeredAt < 10 * 60_000L;
    }

    static String run(String prompt, Set<Tool> available, Planner planner, Executor executor, BooleanSupplier stop) {
        return run(prompt, available, planner, executor, stop, result -> { });
    }

    static String run(String prompt, Set<Tool> available, Planner planner, Executor executor,
                      BooleanSupplier stop, Observer observer) {
        return run(Collections.singletonList(prompt), available, planner, executor, stop, observer, Collections::emptyList);
    }

    /**
     * @param messages what the user sent, each a message of its own: a laptop action must be authorized by one of them,
     *                 never by words from several
     * @param added takes the messages sent since the last call that belong to this turn
     */
    static String run(List<String> messages, Set<Tool> available, Planner planner, Executor executor,
                      BooleanSupplier stop, Observer observer, Supplier<List<String>> added) {
        List<String> asked = new ArrayList<>(messages);
        int additions = 0, dropped = 0;
        List<Result> results = new ArrayList<>();
        Set<String> attempted = new HashSet<>();
        Set<Tool> uncertain = new HashSet<>();
        for (int round = 0; round <= MAX_CALLS; round++) {
            if (stop.getAsBoolean()) return cancelled(results);
            Step step;
            try { step = planner.decide(Collections.unmodifiableList(new ArrayList<>(results))); }
            catch (Exception failure) {
                if (stop.getAsBoolean()) return cancelled(results);
                observer.result(new Result(null, null, Update.problem(State.FAILED, "", "Arc couldn't reach its planner.", Cause.MODEL_UNAVAILABLE)));
                return withResults(results, "I couldn't reach my model just now. " + Cause.MODEL_UNAVAILABLE.next);
            }
            if (stop.getAsBoolean()) return cancelled(results);
            // "Actually, don't" has to count, so nothing decided before the user finished talking is said or done.
            List<String> more = additions < MAX_ADDITIONS ? added.get() : Collections.emptyList();
            if (!more.isEmpty()) {
                additions++;
                asked.addAll(more);
                planner.heard(more);
                round--;
                continue;
            }
            if (step.answer != null && !step.answer.trim().isEmpty()) return step.answer.trim();
            if (step.calls.isEmpty() || results.size() - dropped + step.calls.size() > MAX_CALLS) break;
            for (int i = 0; i < step.calls.size(); i++) {
                if (stop.getAsBoolean()) return cancelled(results);
                Call call = step.calls.get(i);
                // The call before this one may have taken minutes, and the user may have changed their mind since.
                more = i > 0 && additions < MAX_ADDITIONS ? added.get() : Collections.emptyList();
                if (!more.isEmpty()) {
                    additions++;
                    asked.addAll(more);
                    // Every call needs a result before the model can be asked again.
                    for (Call unsent : step.calls.subList(i, step.calls.size())) {
                        results.add(new Result(unsent, Tool.named(unsent.tool), Update.problem(State.CANCELLED, "",
                                "Not sent, because the user added something first. Decide again from their latest message.", Cause.TOOL_POLICY)));
                        dropped++;
                    }
                    planner.heard(more);
                    round--;
                    break;
                }
                Tool tool = Tool.named(call.tool);
                Update update;
                String input = approvedInput(tool, call.input, asked);
                if (tool == Tool.BORIS_LOOKUP && available.contains(Tool.WEB_LOOKUP) && !borisNeeded(asked, results)) {
                    update = Update.problem(State.BLOCKED, "", "Boris wasn't asked, because the user didn't name him. Use web_lookup.", Cause.TOOL_POLICY);
                } else if (tool == null || !available.contains(tool) || input == null) {
                    update = Update.problem(State.BLOCKED, "", "This tool or its input was not authorized. Nothing was sent.", Cause.TOOL_POLICY);
                } else if (uncertain.contains(tool) || !attempted.add(tool.id + '\n' + normalize(input))) {
                    update = Update.problem(State.BLOCKED, "", "This call was already attempted or its delivery is uncertain. Don't retry it automatically.", Cause.TOOL_POLICY);
                } else {
                    try {
                        update = executor.execute(tool, input);
                        if (update == null || !update.terminal()) throw new IOException("Missing final tool status");
                    } catch (Exception failure) {
                        update = Update.problem(State.FAILED, "", "Tool completion could not be confirmed.", Cause.UNKNOWN);
                    }
                }
                if (tool != null && (update.state == State.TIMED_OUT || update.cause == Cause.UNCONFIRMED_DELIVERY
                        || update.cause == Cause.UNREADABLE_THREAD || update.state == State.FAILED && update.cause == Cause.UNKNOWN)) {
                    uncertain.add(tool);
                }
                Result result = new Result(call, tool, update);
                results.add(result);
                observer.result(result);
            }
        }
        observer.result(new Result(null, null, Update.problem(State.FAILED, "", "Arc reached its tool limit.", Cause.TOOL_POLICY)));
        return withResults(results, "I went around in circles on that one and didn't get to an answer.");
    }

    private static final Pattern BORIS = Pattern.compile("(?i)\\bboris\\b");

    /** Boris is for the user's own accounts. Public questions reach him only by name, or when the web didn't answer. */
    private static boolean borisNeeded(List<String> asked, List<Result> results) {
        if (BORIS.matcher(String.join("\n", asked)).find()) return true;
        for (Result result : results) {
            if (result.tool == Tool.WEB_LOOKUP && result.update.state != State.COMPLETED && result.update.cause != Cause.TOOL_POLICY) return true;
        }
        return false;
    }

    private static final Pattern LONG_NUMBER = Pattern.compile("(?:\\d[ .()+-]*){7,}");
    // Not one that could end a phone number, such as 312 555 2010.
    private static final Pattern YEAR = Pattern.compile("(?<![\\d.])(?<!(?<!\\d)\\d{3}[ .)-]{1,2})(?:19|20)\\d\\d(?!\\d)");

    private static String approvedInput(Tool tool, String input, List<String> messages) {
        String prompt = String.join("\n", messages);
        if (tool == null || privateRequest(prompt) || privateRequest(input)) return null;
        String original = normalize(prompt);
        String requested = normalize(input);
        switch (tool) {
            case HERMES_SPECS:
                return input.isEmpty() && original.matches("(?s).*\\b(?:laptop|desktop|computer|hardware|cpu|gpu|ram|vram|specs)\\b.*") ? "" : null;
            case HERMES_HEALTH:
                return input.isEmpty() && liveLaptopRequest(prompt) ? "" : null;
            case HERMES_REQUEST:
                if (input.length() > 500 || requested.isEmpty()) return null;
                String source = null;
                for (String message : messages) if (containsPhrase(normalize(message), requested)) source = message;
                if (source == null) return null;
                ArcOrchestrator.Job proposed = supportedDesktop(ArcOrchestrator.plan(input));
                if (proposed == null) return null;
                if (proposed.capability == ArcOrchestrator.Capability.DESKTOP_STATUS) return input;
                // For mutations the original request, not a substring or the model, must authorize the action.
                for (ArcOrchestrator.Job authorized : ArcOrchestrator.plan(source).jobs) {
                    if (authorized.capability == proposed.capability && authorized.request.equals(proposed.request)) return input;
                }
                return null;
            case ARC_APP:
                ArcAppControl.Action action = ArcAppControl.command(input);
                return action != null && ArcAppControl.authorized(action, messages) ? action.text() : null;
            case WEB_LOOKUP:
                // Goes to a search page that nobody reads, so unlike Boris's it may add words: "and tomorrow?" needs the
                // place from before. Nothing private, secret or like a phone number is ever searched for.
                String search = QUERY_SPACE.matcher(input).replaceAll(" ").trim();
                return search.isEmpty() || search.length() > 200 || credentialLike(search) || LONG_NUMBER.matcher(YEAR.matcher(search).replaceAll("year")).find() ? null : search;
            case BORIS_LOOKUP:
                // Strip planner-added wording rather than rejecting a user-authorized lookup. Never
                // forward arbitrary model/agent text: every term sent must still come from this turn.
                if (!QUERY.matcher(input).matches()) return null;
                Set<String> words = new HashSet<>(Arrays.asList(original.split(WORD_BREAK)));
                Map<String, String> terms = new HashMap<>();
                for (String token : QUERY_SPACE.split(prompt)) {
                    String term = QUERY_EDGES.matcher(token).replaceAll("");
                    if (!QUERY.matcher(term).matches()) continue;
                    String key = term.toLowerCase(Locale.ROOT);
                    terms.putIfAbsent(key, key.matches("[\\p{L}\\p{N}]+") ? key : term);
                }
                List<String> query = new ArrayList<>();
                for (String token : QUERY_SPACE.split(input)) {
                    String key = QUERY_EDGES.matcher(token).replaceAll("").toLowerCase(Locale.ROOT);
                    String term = terms.get(key);
                    if (term == null) {
                        String stem = POSSESSIVE.matcher(key).replaceFirst("");
                        term = terms.get(stem);
                        if (term == null) term = terms.get(stem + "'s");
                        if (term == null) term = terms.get(stem + "’s");
                    }
                    if (term != null) {
                        query.add(term);
                        continue;
                    }
                    for (String part : key.split(WORD_BREAK)) {
                        if (!part.isEmpty() && words.contains(part)) query.add(part);
                    }
                }
                String approved = String.join(" ", query).replace('’', '\'');
                return !QUERY.matcher(approved).matches() || privateRequest(approved)
                        || credentialLike(approved)
                        || privateRequest(approved.replaceAll(WORD_BREAK, " ")) ? null : approved;
            default: return null;
        }
    }

    /** Whether the web was read for this turn, so an answer about current facts has something behind it. */
    static boolean readTheWeb(List<Result> results) {
        for (Result result : results) if (result.tool == Tool.WEB_LOOKUP && result.update.state == State.COMPLETED) return true;
        return false;
    }

    /** Now, as the model reads it: the day for "tomorrow" and "how long until", the zone for times elsewhere. */
    static String clock(java.time.ZonedDateTime now) {
        return now.format(java.time.format.DateTimeFormatter.ofPattern("EEEE d MMMM yyyy, HH:mm", Locale.ENGLISH))
                + " in " + now.getZone().getId() + " (UTC" + (now.getOffset().getTotalSeconds() == 0 ? "" : now.getOffset().getId()) + ")";
    }

    static boolean credentialLike(String text) {
        return ArcRoutingLearning.sensitiveText(text) || CREDENTIAL_LIKE.matcher(text).find();
    }

    private static boolean containsPhrase(String original, String phrase) {
        return Pattern.compile("(?<![\\p{L}\\p{N}])" + Pattern.quote(phrase) + "(?![\\p{L}\\p{N}])").matcher(original).find();
    }

    static ArcOrchestrator.Job supportedDesktop(ArcOrchestrator.Plan plan) {
        if (plan.jobs.size() != 1) return null;
        ArcOrchestrator.Job job = plan.jobs.get(0);
        switch (job.capability) {
            case DESKTOP_APP: case DESKTOP_STATUS: case WINDOWS: return job;
            default: return null;
        }
    }

    static boolean repairable(Tool tool, Update update) {
        return (tool == Tool.HERMES_REQUEST || tool == Tool.HERMES_SPECS || tool == Tool.HERMES_HEALTH)
                && update.state == State.FAILED && update.cause == Cause.INVALID_RESULT && threadId(update.remoteId);
    }

    static boolean threadId(String id) { return id.matches("[0-9]{1,16}\\.[0-9]{1,9}"); }

    static String logEntry(String tool, Update update, long time, long elapsedMs) {
        return time + "|" + tool + "|" + update.state.name() + "|" + update.cause.name() + "|" + elapsedMs;
    }

    static final String STOPPED = "Okay, I stopped.";

    private static String cancelled(List<Result> results) {
        return withResults(results, STOPPED);
    }

    private static String withResults(List<Result> results, String message) {
        StringBuilder answer = new StringBuilder(message);
        for (Result result : results) if (result.tool != null && result.update.cause != Cause.TOOL_POLICY
                && !(result.tool == Tool.WEB_LOOKUP && result.update.state == State.COMPLETED)) {
            answer.append("\n\n").append(result.update.state == State.COMPLETED
                    ? (result.tool == Tool.ARC_APP ? "" : result.tool == Tool.BORIS_LOOKUP ? "Boris: " : "Hermes: ") + result.update.detail
                    : result.tool.outcome(result.update.detail));
        }
        return answer.toString();
    }

    private static String normalize(String value) {
        return value.toLowerCase(Locale.ROOT).replace('’', '\'').trim().replaceAll("\\s+", " ").replaceFirst("[.!?]+$", "");
    }
}
