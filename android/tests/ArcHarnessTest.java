package dev.horizon.voice;

import java.util.ArrayList;
import java.util.EnumSet;
import java.util.List;
import java.util.Set;

import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

public final class ArcHarnessTest {
    public static void main(String[] args) {
        modelCanCombineResearchAndSpecs();
        researchQueriesDiscardPlannerAddedWords();
        answersWithoutToolsAndReusesSpecs();
        rejectsInventedToolsAndUnsafeForwarding();
        doesNotActOnQuotedOrNegatedRequests();
        replansAfterFailureWithoutRepeating();
        failureLogAndConsent();
        System.out.println("Arc harness tests passed");
    }

    private static void modelCanCombineResearchAndSpecs() {
        String prompt = "What's the best 1B model and can I make one on my laptop?";
        List<ArcHarness.Tool> calls = new ArrayList<>();
        String answer = ArcHarness.run(prompt, EnumSet.allOf(ArcHarness.Tool.class), results -> {
            if (results.isEmpty()) return ArcHarness.Step.call(
                    new ArcHarness.Call("1", "boris_lookup", "the best 1B model"),
                    new ArcHarness.Call("2", "hermes_specs", ""));
            check(results.size() == 2 && results.get(0).update.detail.contains("research")
                    && results.get(1).update.detail.contains("RAM"), "Planner must get both correlated results");
            return ArcHarness.Step.answer("The model should fit in 16 GiB RAM.");
        }, (tool, input) -> {
            calls.add(tool);
            return Update.of(State.COMPLETED, tool == ArcHarness.Tool.HERMES_SPECS ? "16 GiB RAM" : "public research");
        }, () -> false);
        check(calls.equals(List.of(ArcHarness.Tool.BORIS_LOOKUP, ArcHarness.Tool.HERMES_SPECS)) && answer.contains("fit"),
                "Arc must use both chosen agents and synthesize their results");
    }

    private static void researchQueriesDiscardPlannerAddedWords() {
        String prompt = "Use Arc web to find the official Python documentation and ask Boris to independently verify the same link.";
        List<String> queries = new ArrayList<>();
        ArcHarness.run(prompt, EnumSet.of(ArcHarness.Tool.ARC_WEB, ArcHarness.Tool.BORIS_LOOKUP), results -> {
            if (results.isEmpty()) return ArcHarness.Step.call(
                    new ArcHarness.Call("1", "arc_web", "Search for the official Python documentation homepage"),
                    new ArcHarness.Call("2", "boris_lookup", "Search for the official Python documentation homepage"));
            check(results.size() == 2 && results.stream().allMatch(r -> r.update.state == State.COMPLETED),
                    "Both explicit research routes should run after planner-only wording is removed");
            return ArcHarness.Step.answer("Both searches found the same documentation link.");
        }, (tool, input) -> {
            queries.add(input);
            return Update.of(State.COMPLETED, "Python documentation result");
        }, () -> false);
        check(queries.size() == 2 && queries.stream().allMatch(q -> q.contains("python")
                        && q.contains("documentation") && !q.contains("search") && !q.contains("homepage")),
                "Only query words authorized by the current user turn may reach research tools");
    }

    private static void answersWithoutToolsAndReusesSpecs() {
        String answer = ArcHarness.run("Can my laptop run a model?", Set.of(ArcHarness.Tool.ARC_WEB),
                history -> ArcHarness.Step.answer("Based on the saved specs, yes."),
                (tool, input) -> { throw new AssertionError("No delegation needed"); }, () -> false);
        check(answer.contains("saved specs"), "Arc can answer without delegation");
        check(ArcHarness.liveLaptopRequest("Is my laptop running right now? Is it overheating?")
                && !ArcHarness.liveLaptopRequest("Can my laptop run a model?"), "Separate live observations from stable specs");
    }

    private static void rejectsInventedToolsAndUnsafeForwarding() {
        String answer = ArcHarness.run("Look up public info about 1B models", Set.of(ArcHarness.Tool.BORIS_LOOKUP), results -> {
            if (results.isEmpty()) return ArcHarness.Step.call(
                    new ArcHarness.Call("1", "hermes_repair", ""),
                    new ArcHarness.Call("2", "boris_lookup", "private text from a previous result"));
            check(results.size() == 2 && results.stream().allMatch(r -> r.update.state == State.BLOCKED),
                    "Invalid proposals must go back to Arc as blocked");
            return ArcHarness.Step.answer("Nothing was sent.");
        }, (tool, input) -> { throw new AssertionError("Unsafe call reached executor"); }, () -> false);
        check(answer.equals("Nothing was sent.") && ArcHarness.privateRequest("Hey what's up, anything important in my mails?"),
                "Mail stays local and model-invented calls cannot run");
    }

    private static void failureLogAndConsent() {
        Update unknown = new Update(State.TIMED_OUT, "100.01", "not confirmed");
        check(ArcHarness.repairable(ArcHarness.Tool.HERMES_REQUEST, unknown) == false,
                "A timeout alone is not a diagnosis and must not trigger repair");
        Update broken = Update.problem(State.FAILED, "100.01", "SECRET must not enter the log", ArcOrchestrator.Cause.INVALID_RESULT);
        check(ArcHarness.repairable(ArcHarness.Tool.HERMES_REQUEST, broken), "Verified reply-format failure can offer repair");
        check(!ArcHarness.logEntry(ArcHarness.Tool.HERMES_REQUEST.name(), broken, 123, 99).contains("SECRET"),
                "Journal must contain fixed codes and metadata, not raw text");
        check(ArcHarness.approvesRepair("Yes, ask Hermes.") && !ArcHarness.approvesRepair("Yes, what's the weather?"),
                "Only an explicit immediate affirmative may consume pending approval");
        check(ArcHarness.repairApproved("Yes", "100.01", "channel:hermes:arc", "channel:hermes:arc", 1000, 2000),
                "Explicit approval applies to the current correlated task");
        check(!ArcHarness.repairApproved("Yes", "100.01", "channel:hermes:arc", "new:hermes:arc", 1000, 2000)
                        && !ArcHarness.repairApproved("Yes", "100.01", "channel:hermes:arc", "channel:hermes:arc", 1000, 601000),
                "A different destination or expired offer must not dispatch");
    }

    private static void doesNotActOnQuotedOrNegatedRequests() {
        for (String prompt : List.of("Don't open Calculator on my laptop.", "What does 'open Calculator on my laptop' mean?")) {
            ArcHarness.run(prompt, Set.of(ArcHarness.Tool.HERMES_REQUEST), history -> history.isEmpty()
                            ? ArcHarness.Step.call(new ArcHarness.Call("1", "hermes_request", "open Calculator on my laptop"))
                            : ArcHarness.Step.answer("Nothing opened."),
                    (tool, input) -> { throw new AssertionError("Unauthorized mutation: " + prompt); }, () -> false);
        }
    }

    private static void replansAfterFailureWithoutRepeating() {
        List<ArcHarness.Tool> attempts = new ArrayList<>();
        List<ArcHarness.Result> observed = new ArrayList<>();
        String reply = ArcHarness.run("Look up current weather in Chicago", Set.of(ArcHarness.Tool.ARC_WEB, ArcHarness.Tool.BORIS_LOOKUP),
                results -> {
                    if (results.isEmpty()) return ArcHarness.Step.call(new ArcHarness.Call("1", "boris_lookup", "weather in Chicago"));
                    if (results.size() == 1) {
                        check(results.get(0).update.cause == ArcOrchestrator.Cause.NO_ACK, "Supply verified failure state to the planner");
                        return ArcHarness.Step.call(new ArcHarness.Call("2", "boris_lookup", "current weather in Chicago"),
                                new ArcHarness.Call("3", "arc_web", "weather in Chicago"));
                    }
                    check(results.get(1).update.cause == ArcOrchestrator.Cause.TOOL_POLICY, "An uncertain send must not be retried by rephrasing");
                    return ArcHarness.Step.answer("Arc web found a forecast.");
                }, (tool, input) -> {
                    attempts.add(tool);
                    return tool == ArcHarness.Tool.ARC_WEB ? Update.of(State.COMPLETED, "forecast")
                            : Update.problem(State.TIMED_OUT, "100.01", "No acknowledgment", ArcOrchestrator.Cause.NO_ACK);
                }, () -> false, observed::add);
        check(reply.contains("forecast") && attempts.equals(List.of(ArcHarness.Tool.BORIS_LOOKUP, ArcHarness.Tool.ARC_WEB))
                && observed.size() == 3, "Try the alternative, not the original send again; observe all outcomes");
    }

    private static void check(boolean ok, String message) {
        if (!ok) throw new AssertionError(message);
    }
}
