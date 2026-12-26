package dev.horizon.voice;

import java.util.ArrayList;
import java.util.EnumSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.atomic.AtomicBoolean;

import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

public final class ArcHarnessTest {
    public static void main(String[] args) {
        modelCanCombineResearchAndSpecs();
        researchQueriesDiscardPlannerAddedWords();
        researchQueriesKeepAuthorizedPunctuation();
        researchQueriesRejectCredentials();
        researchQueriesNormalizeApostrophesForCityLookups();
        removedArcWebRouteIsRejected();
        arcSearchesTheWebItself();
        borisIsAskedOnlyByNameOrAfterAFailedSearch();
        searchPagesNeverBecomeTheReply();
        theClockNamesTheDayAndZone();
        answersWithoutToolsAndReusesSpecs();
        rejectsInventedToolsAndUnsafeForwarding();
        doesNotActOnQuotedOrNegatedRequests();
        replansAfterFailureWithoutRepeating();
        accountQuestionsAreReadOnly();
        failureLogAndConsent();
        cancellationBlocksRemainingCalls();
        correctionStopsTheNextCall();
        executorFailureIsNotSuccess();
        System.out.println("Arc harness tests passed");
    }

    private static void modelCanCombineResearchAndSpecs() {
        String prompt = "Ask Boris what's the best 1B model, and can I make one on my laptop?";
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
        String prompt = "Ask Boris to find the official Python documentation.";
        List<String> queries = new ArrayList<>();
        ArcHarness.run(prompt, EnumSet.of(ArcHarness.Tool.BORIS_LOOKUP), results -> {
            if (results.isEmpty()) return ArcHarness.Step.call(
                    new ArcHarness.Call("1", "boris_lookup", "Search for the official Python documentation homepage"));
            check(results.size() == 1 && results.get(0).update.state == State.COMPLETED,
                    "Only Boris should handle public research");
            return ArcHarness.Step.answer("Boris found the documentation link.");
        }, (tool, input) -> {
            queries.add(input);
            return Update.of(State.COMPLETED, "Python documentation result");
        }, () -> false);
        check(queries.size() == 1 && queries.get(0).contains("python")
                        && queries.get(0).contains("documentation") && !queries.get(0).contains("search")
                        && !queries.get(0).contains("homepage"),
                "Only query words authorized by the current user turn may reach Boris");
    }

    private static void researchQueriesKeepAuthorizedPunctuation() {
        checkQuery("node.js releases", "node.js releases", "node.js releases");
        checkQuery("covid-19 cases", "covid-19 cases", "covid-19 cases");
        checkQuery("1,000 yen", "1,000 yen", "1,000 yen");
        checkQuery("Boeing 737-800", "Boeing 737-800", "boeing 737-800");
        checkQuery("RTX-4090 specs", "RTX-4090 specs", "RTX-4090 specs");
        checkQuery("state-of-the-art-technology 2026", "state-of-the-art-technology 2026", "state-of-the-art-technology 2026");
        checkQuery("St. John's", "St. John's", "st John's");
        checkQuery("look up python 3.12", "python 3", "python 3");
        checkQuery("what's new in C++26", "C++ 26 new", "c 26 new");
        checkQuery("AT&T's bonds", "at&t's bonds", "AT&T's bonds");
        checkQuery("AT&T’s bonds", "at&t bonds", "AT&T's bonds");
        checkQuery("AT&T bonds", "at&t's bonds", "AT&T bonds");
        checkQuery("C++ vs C#", "C++ vs C#", "C++ vs C#");
        checkQuery("C++", "C#", "c");
        checkQuery("C#", "C++", "c");
        checkQuery("About (3.12),\t(3.5%).", "about (3.12), (3.5%)?", "about 3.12 3.5%");
        checkQuery("Compare node.js(v22)-LTS releases.", "node.js(v22)-LTS releases", "node.js(v22)-LTS releases");
        check(queriesFor("When was Python 3.12 released?", "python 3.12 release date").equals(List.of("python 3.12")),
                "Keep the version but don't send planner-added date wording");
        check(queriesFor("Python 3.12 release date", "python 3.12 release date").equals(List.of("python 3.12 release date"))
                && queriesFor("C++ popularity", "c++ popularity").equals(List.of("C++ popularity"))
                && queriesFor("C++ and C# popularity", "C++ and C# popularity").equals(List.of("C++ and C# popularity"))
                && queriesFor("AT&T bonds 3.5% APR", "at&t bonds 3.5% APR").equals(List.of("AT&T bonds 3.5% apr")),
                "Keep original punctuated terms intact regardless of planner casing");
        checkQuery("C and T, AT, 3 5, C+++ and Python", "C++ C# AT&T 3.5% Python", "c c at t 3 5 python");
        checkQuery("Python 3.12; C++", "3 12 C C#", "3 12 c c");
        check(queriesFor("C++ popularity and check my inbox", "C++ popularity").isEmpty()
                && queriesFor("C++ popularity", "C++ popularity and my files").isEmpty()
                && queriesFor("C++ and my&account", "C++ my&account").isEmpty()
                && queriesFor("my other account", "my unrelated account").isEmpty()
                && queriesFor("C++ popularity <@U12345678>", "C++ popularity <@U12345678>").isEmpty(),
                "Private text and Slack markup remain blocked");
        for (String invalid : List.of("node@js", "node:js", "node/js", "a".repeat(241))) {
            check(queriesFor(invalid, invalid).isEmpty(), "Query limit must still reject " + invalid);
        }
        String atLimit = "a".repeat(240);
        checkQuery(atLimit, atLimit, atLimit);

        String request = "Look up " + queriesFor("C++ popularity", "C++ popularity").get(0);
        ArcOrchestrator.Job research = new ArcOrchestrator.Job(ArcOrchestrator.Capability.CLOUD_LOOKUP, request, true);
        check(!SlackTaskSession.publicChannelAllows("selected", "selected", "", research)
                && !SlackTaskSession.publicChannelAllows("selected", "selected", "other", research)
                && SlackTaskSession.publicChannelAllows("selected", "selected", "selected", research),
                "Punctuated research still needs expanded consent in the selected public channel");
    }

    private static void researchQueriesRejectCredentials() {
        String google = "AI" + "za" + "FAKE0".repeat(7);
        for (String token : List.of("sk" + "-" + "fake".repeat(4),
                "xox" + "b-" + "fake".repeat(4), "ghp" + "_" + "FAKE01".repeat(6),
                "github" + "_pat_" + "F".repeat(22) + "_" + "0".repeat(59),
                "xapp" + "-1-A000FAKE0-1234567890123-" + "0".repeat(64), "gl" + "pat-" + "fake".repeat(5), google)) {
            check(ArcRoutingLearning.sensitiveText("Sample (" + token + ")."), "Recognize the synthetic credential shape");
            check(queriesFor("Find documentation for " + token, "documentation " + token).isEmpty(),
                    "No approved query carrying a credential may reach Boris");
        }
        checkQuery("Find Python 3.12 docs alongside " + google, "Python 3.12 docs", "python 3.12 docs");

        String shortMixed = "fake".repeat(2) + "0".repeat(3);
        for (String safe : List.of(shortMixed, "whisper-large-v3-turbo", "covid-19", "RTX-4090", "737-800")) {
            check(!ArcHarness.credentialLike(safe) && queriesFor(safe, safe).size() == 1, "Ordinary terms stay searchable: " + safe);
        }
        for (String token : List.of(shortMixed + "0", "0" + "fake".repeat(3), "test-" + shortMixed + "0")) {
            check(ArcHarness.credentialLike("Look up " + token), "Saved lookups use the same credential check");
            check(queriesFor("Find documentation for " + token, "documentation " + token).isEmpty(),
                    "An unbroken run of 12 letters and digits containing both must block the lookup");
        }
        checkQuery("Find Python 3.12 docs alongside " + shortMixed + "0", "Python 3.12 docs", "python 3.12 docs");
    }

    private static void researchQueriesNormalizeApostrophesForCityLookups() {
        String query = "population of St. John’s";
        List<String> approved = queriesFor("Look up " + query, query);
        check(approved.equals(List.of("population of st John's")), "Straighten apostrophes in the approved city query");
        ArcOrchestrator.Job job = new ArcOrchestrator.Job(ArcOrchestrator.Capability.CLOUD_LOOKUP, "Look up " + approved.get(0), true);
        check(SlackTaskSession.publicChannelAllows("selected", "selected", "", job), "The city query needs only limited consent");

        SlackTaskSession.Reply wrongCity = new SlackTaskSession.Reply("U12345678", "100.01", "100.02", "St. John's Wood has 100,000 residents.");
        for (String city : List.of("St. John's", "St. John’s", "St John's")) {
            String answer = city + " has 100,000 residents.";
            SlackTaskSession.Reply reply = new SlackTaskSession.Reply(wrongCity.user, wrongCity.thread, "100.03", answer);
            Update result = new SlackTaskSession(() -> 0, ms -> { throw new AssertionError("Expected a final plain reply for " + city); })
                    .waitForReply(reply.user, reply.thread, job.id, 1, () -> new SlackTaskSession.ReplyBatch(List.of(wrongCity, reply), true, 0),
                            body -> Update.of(State.COMPLETED, body), update -> {}, () -> false, job);
            check(result.state == State.COMPLETED && answer.equals(result.detail), "Only a plain population answer for the requested city completes the lookup");
        }
    }

    private static void checkQuery(String prompt, String input, String expected) {
        List<String> actual = queriesFor(prompt, input);
        check(actual.equals(List.of(expected)), "For '" + input + "' in '" + prompt + "', expected '" + expected + "', got " + actual);
    }

    private static List<String> queriesFor(String prompt, String input) {
        List<String> queries = new ArrayList<>();
        ArcHarness.run(prompt, Set.of(ArcHarness.Tool.BORIS_LOOKUP), results -> results.isEmpty()
                        ? ArcHarness.Step.call(new ArcHarness.Call("1", "boris_lookup", input)) : ArcHarness.Step.answer("Done."),
                (tool, approved) -> {
                    queries.add(approved);
                    return Update.of(State.COMPLETED, "Public answer");
                }, () -> false);
        return queries;
    }

    private static void removedArcWebRouteIsRejected() {
        check(ArcHarness.Tool.named("arc_web") == null, "Arc Web must not be exposed as a planner tool");
        List<ArcHarness.Result> results = new ArrayList<>();
        ArcHarness.run("Look up Python documentation", Set.of(ArcHarness.Tool.BORIS_LOOKUP), history ->
                        history.isEmpty()
                                ? ArcHarness.Step.call(new ArcHarness.Call("1", "arc_web", "Python documentation"))
                                : ArcHarness.Step.answer("Arc Web is unavailable."),
                (tool, input) -> { throw new AssertionError("Removed Arc Web route must not execute"); },
                () -> false, results::add);
        check(results.size() == 1 && results.get(0).update.state == State.BLOCKED,
                "Arc Web must no longer be an available research route");
    }

    private static void arcSearchesTheWebItself() {
        check(searchesFor("and tomorrow?", "weather in Chicago tomorrow").equals(List.of("weather in Chicago tomorrow")),
                "A follow-up may name what the earlier messages were about");
        check(searchesFor("Python news", " latest \n Python  release ").equals(List.of("latest Python release")), "Spaces are tidied");
        String key = "sk" + "-" + "fake".repeat(4);
        for (String unsafe : List.of("", "who owns " + key, "who called from +1 (312) 555-0100", "312 555 2010", "4111 1111 1111 1111", "a ".repeat(120))) {
            check(searchesFor("look this up: " + unsafe, unsafe).isEmpty(), "Must not be searched for: " + unsafe);
        }
        for (String safe : List.of("RTX 4090 vs 5090 2026", "football results 2026-01-02")) {
            check(searchesFor(safe, safe).size() == 1, "Model numbers and years stay searchable: " + safe);
        }
    }

    private static List<String> searchesFor(String prompt, String input) {
        List<String> searches = new ArrayList<>();
        ArcHarness.run(prompt, Set.of(ArcHarness.Tool.WEB_LOOKUP), results -> results.isEmpty()
                ? ArcHarness.Step.call(new ArcHarness.Call("1", "web_lookup", input)) : ArcHarness.Step.answer("Done."), (tool, approved) -> {
            searches.add(approved);
            return Update.of(State.COMPLETED, "Results");
        }, () -> false);
        return searches;
    }

    private static void borisIsAskedOnlyByNameOrAfterAFailedSearch() {
        check(lookupsFor("best 1B model", false).equals(List.of(ArcHarness.Tool.WEB_LOOKUP)), "Arc's own search is enough");
        check(lookupsFor("best 1B model", true).equals(List.of(ArcHarness.Tool.WEB_LOOKUP, ArcHarness.Tool.BORIS_LOOKUP)), "Boris is there when the web isn't");
        check(lookupsFor("ask Boris for the best 1B model", false).equals(List.of(ArcHarness.Tool.WEB_LOOKUP, ArcHarness.Tool.BORIS_LOOKUP)), "and whenever the user names him");
    }

    private static List<ArcHarness.Tool> lookupsFor(String prompt, boolean offline) {
        List<ArcHarness.Tool> ran = new ArrayList<>();
        ArcHarness.run(prompt, EnumSet.of(ArcHarness.Tool.WEB_LOOKUP, ArcHarness.Tool.BORIS_LOOKUP), results -> {
            if (results.isEmpty()) return ArcHarness.Step.call(new ArcHarness.Call("1", "web_lookup", "best 1B model"));
            if (results.size() == 1) return ArcHarness.Step.call(new ArcHarness.Call("2", "boris_lookup", "best 1B model"));
            return ArcHarness.Step.answer("Done.");
        }, (tool, input) -> {
            ran.add(tool);
            return offline && tool == ArcHarness.Tool.WEB_LOOKUP ? Update.problem(State.BLOCKED, "", "Offline.", ArcOrchestrator.Cause.CONNECTION)
                    : Update.of(State.COMPLETED, "Found.");
        }, () -> false);
        return ran;
    }

    private static void searchPagesNeverBecomeTheReply() {
        List<ArcHarness.Result> seen = new ArrayList<>();
        String reply = ArcHarness.run("best 1B model", Set.of(ArcHarness.Tool.WEB_LOOKUP), results -> {
            if (results.isEmpty()) return ArcHarness.Step.call(new ArcHarness.Call("1", "web_lookup", "best 1B model"));
            throw new java.io.IOException("The model is busy");
        }, (tool, input) -> Update.of(State.COMPLETED, "RAW PAGE TEXT"), () -> false, seen::add);
        check(!reply.contains("RAW PAGE"), "A failed answer must not show search pages as Arc's own words: " + reply);
        check(ArcHarness.readTheWeb(seen) && !ArcHarness.readTheWeb(List.of()), "Arc knows whether it read the web");
    }

    private static void theClockNamesTheDayAndZone() {
        check(ArcHarness.clock(java.time.ZonedDateTime.of(2026, 1, 2, 9, 5, 0, 0, java.time.ZoneId.of("Europe/Paris")))
                .equals("Friday 2 January 2026, 09:05 in Europe/Paris (UTC+01:00)"), "Date, time and zone");
        check(ArcHarness.clock(java.time.ZonedDateTime.of(2026, 1, 2, 9, 5, 0, 0, java.time.ZoneId.of("Europe/London"))).endsWith("(UTC)"), "No offset");
    }

    private static void answersWithoutToolsAndReusesSpecs() {
        String answer = ArcHarness.run("Can my laptop run a model?", Set.of(ArcHarness.Tool.BORIS_LOOKUP),
                history -> ArcHarness.Step.answer("Based on the saved specs, yes."),
                (tool, input) -> { throw new AssertionError("No delegation needed"); }, () -> false);
        check(answer.contains("saved specs"), "Arc can answer without delegation");
        check(ArcHarness.liveLaptopRequest("ask Hermes if my laptop is ok") && ArcHarness.liveLaptopRequest("is my laptop doing okay")
                && !ArcHarness.liveLaptopRequest("which laptop is ok for games"), "Asking whether the laptop is ok is a health check");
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

    private static void accountQuestionsAreReadOnly() {
        for (String ask : new String[]{"anything important in my mails?", "What's on my calendar tomorrow?", "do I have meetings today", "did anyone reply to my email about the flat",
                "Can you check my inbox", "what emails do I need to answer", "ask Boris to check my Gmail"}) {
            ArcOrchestrator.Plan plan = ArcHarness.accountPlan(ask);
            check(ArcHarness.privateRequest(ask) && plan.jobs.size() == 1 && plan.jobs.get(0).request.equals(ask)
                    && plan.jobs.get(0).capability == ArcOrchestrator.Capability.ACCOUNT_LOOKUP, "Boris checks: " + ask);
        }
        for (String ask : new String[]{"send an email to Sam", "check my inbox and delete the spam", "Can you reply to my last email", "ask Boris to cancel my appointments",
                "I want you to archive my mail", "add lunch to my calendar", "what's the password in my email", "check my email and my files", "read my Notion",
                "check my mail on the laptop", "any email from sam@example.com"}) {
            check(ArcHarness.accountPlan(ask).jobs.isEmpty() && ArcHarness.accountPlan(ask).reply.endsWith("Nothing was sent."), "refused: " + ask);
        }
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
        String reply = ArcHarness.run("Look up current weather in Chicago", Set.of(ArcHarness.Tool.BORIS_LOOKUP),
                results -> {
                    if (results.isEmpty()) return ArcHarness.Step.call(new ArcHarness.Call("1", "boris_lookup", "weather in Chicago"));
                    check(results.get(0).update.cause == ArcOrchestrator.Cause.NO_ACK, "Supply verified failure state to the planner");
                    if (results.size() == 1) {
                        return ArcHarness.Step.call(new ArcHarness.Call("2", "boris_lookup", "current weather in Chicago"));
                    }
                    check(results.get(1).update.cause == ArcOrchestrator.Cause.TOOL_POLICY,
                            "An uncertain send must block a retry instead of trying another search provider");
                    return ArcHarness.Step.answer("Boris delivery is uncertain; check the original thread.");
                }, (tool, input) -> {
                    attempts.add(tool);
                    return Update.problem(State.TIMED_OUT, "100.01", "No acknowledgment", ArcOrchestrator.Cause.NO_ACK);
                }, () -> false, observed::add);
        check(reply.contains("uncertain") && attempts.equals(List.of(ArcHarness.Tool.BORIS_LOOKUP))
                        && observed.size() == 2 && observed.get(1).update.cause == ArcOrchestrator.Cause.TOOL_POLICY,
                "An uncertain Boris lookup must not be retried by rephrasing");
    }

    private static void cancellationBlocksRemainingCalls() {
        AtomicBoolean cancel = new AtomicBoolean();
        List<ArcHarness.Tool> calls = new ArrayList<>();
        String reply = ArcHarness.run("Ask Boris what's the best 1B model, and can I make one on my laptop?",
                EnumSet.allOf(ArcHarness.Tool.class), results -> ArcHarness.Step.call(
                        new ArcHarness.Call("1", "boris_lookup", "the best 1B model"),
                        new ArcHarness.Call("2", "hermes_specs", "")),
                (tool, input) -> {
                    calls.add(tool);
                    cancel.set(true);
                    return Update.of(State.CANCELLED, "Stopped by Boris.");
                }, cancel::get);
        check(calls.equals(List.of(ArcHarness.Tool.BORIS_LOOKUP)), "Queued calls must not dispatch after cancellation");
        check(reply.startsWith("Okay, I stopped.") && reply.contains("Stopped by Boris"), "Report the real stop outcome");
    }

    private static void correctionStopsTheNextCall() {
        List<ArcHarness.Tool> calls = new ArrayList<>();
        List<String> waiting = new ArrayList<>(), heard = new ArrayList<>();
        ArcHarness.Planner planner = new ArcHarness.Planner() {
            @Override public ArcHarness.Step decide(List<ArcHarness.Result> results) {
                if (results.isEmpty()) return ArcHarness.Step.call(new ArcHarness.Call("1", "boris_lookup", "the best 1B model"),
                        new ArcHarness.Call("2", "hermes_specs", ""));
                check(results.size() == 2 && results.get(1).call.id.equals("2") && results.get(1).update.state == State.CANCELLED,
                        "The model learns the second call wasn't sent");
                return ArcHarness.Step.answer("Okay, I left the laptop alone.");
            }
            @Override public void heard(List<String> messages) { heard.addAll(messages); }
        };
        String reply = ArcHarness.run(List.of("Ask Boris what's the best 1B model, and can I make one on my laptop?"),
                EnumSet.allOf(ArcHarness.Tool.class), planner, (tool, input) -> {
                    calls.add(tool);
                    waiting.add("don't check the laptop");
                    return Update.of(State.COMPLETED, "Found one.");
                }, () -> false, result -> { }, () -> {
                    List<String> taken = new ArrayList<>(waiting);
                    waiting.clear();
                    return taken;
                });
        check(calls.equals(List.of(ArcHarness.Tool.BORIS_LOOKUP)), "A correction during one call stops the next");
        check(heard.equals(List.of("don't check the laptop")) && reply.startsWith("Okay, I left"), "and the model decides again");
    }

    private static void executorFailureIsNotSuccess() {
        List<ArcHarness.Result> observed = new ArrayList<>();
        ArcHarness.run("Look up current weather in Chicago", Set.of(ArcHarness.Tool.BORIS_LOOKUP), results -> {
            if (results.isEmpty()) return ArcHarness.Step.call(new ArcHarness.Call("1", "boris_lookup", "weather in Chicago"));
            return ArcHarness.Step.answer("done");
        }, (tool, input) -> { throw new java.io.IOException("connection reset"); }, () -> false, observed::add);
        check(observed.size() == 1 && observed.get(0).update.state == State.FAILED,
                "A connection failure is reported as failed, never as completed");
        List<ArcHarness.Result> unfinished = new ArrayList<>();
        ArcHarness.run("Look up current weather in Chicago", Set.of(ArcHarness.Tool.BORIS_LOOKUP), results -> {
            if (results.isEmpty()) return ArcHarness.Step.call(new ArcHarness.Call("1", "boris_lookup", "weather in Chicago"));
            return ArcHarness.Step.answer("done");
        }, (tool, input) -> Update.of(State.RUNNING, "still going"), () -> false, unfinished::add);
        check(unfinished.size() == 1 && unfinished.get(0).update.state == State.FAILED,
                "A non-terminal tool status is not treated as a result");
    }

    private static void check(boolean ok, String message) {
        if (!ok) throw new AssertionError(message);
    }
}
