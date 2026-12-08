package dev.horizon.voice;

import java.util.EnumSet;
import java.util.List;

import static dev.horizon.voice.ArcHarness.Tool;
import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

public final class ArcRoutingLearningTest {
    private static final long NOW = 1_800_000_000_000L;
    private static final String TECH = "Where is the documentation for Python?";
    private static final String GENERAL = "What is the population of Chicago?";
    private static final EnumSet<Tool> WEB = EnumSet.of(Tool.ARC_WEB, Tool.BORIS_LOOKUP);

    public static void main(String[] args) {
        scoresAnswersRatherThanDeliveries();
        keepsCurrentResearchSeparateFromTechnicalTopics();
        currentResearchRequiresIndependentVerification();
        persistsAndAdaptsToNewEvidence();
        periodicallyReconsidersTheOtherRoute();
        rejectsBadGradesAndKeepsSensitiveTextOut();
        System.out.println("Arc automatic routing learning tests passed");
    }

    private static void scoresAnswersRatherThanDeliveries() {
        ArcRoutingLearning memory = new ArcRoutingLearning();
        memory.learn(TECH, List.of(result(Tool.ARC_WEB, State.COMPLETED, "A relevant answer and sources"),
                result(Tool.BORIS_LOOKUP, State.COMPLETED, "An irrelevant but delivered reply"),
                result(Tool.HERMES_HEALTH, State.COMPLETED, "Do not send laptop temperature to evaluator")), answers -> {
            require(answers.size() == 2, "Only completed research results reach the evaluator");
            return "2,0";
        }, NOW);
        require(!memory.hint(TECH, WEB, NOW).contains("prefer"), "One observation must not pick a winner");
        for (int i = 1; i < 3; i++) {
            memory.learn(TECH, pair(), ignored -> "2,0", NOW + i);
        }
        require(memory.hint(TECH, WEB, NOW + 3).contains("prefer arc_web"), "Quality, not successful transport, should drive preference");
        require(memory.hint(GENERAL, WEB, NOW + 3).isEmpty(), "Do not transfer a preference to unrelated research");
        require(memory.hint(TECH, EnumSet.of(Tool.BORIS_LOOKUP), NOW + 3).isEmpty(), "A disabled route is never preferred");
        require(memory.hint("Ask Boris to look up Python documentation", WEB, NOW + 3).isEmpty(), "Explicit requests override learned preferences");
    }

    private static void keepsCurrentResearchSeparateFromTechnicalTopics() {
        ArcRoutingLearning memory = new ArcRoutingLearning();
        String currentPython = "What is the latest Python release today?";
        for (int i = 0; i < 3; i++) memory.learn(currentPython, currentPair(), ignored -> "2,0", NOW + i);
        String summary = memory.summary(NOW + 3);
        require(summary.contains("- current:") && !summary.contains("- technical:"),
                "Recency-sensitive Python research must not inherit stable technical-topic scores");
    }

    private static void currentResearchRequiresIndependentVerification() {
        String prompt = "What is the latest Python release today?";
        require(ArcRoutingLearning.isCurrentResearch(prompt),
                "Latest-version questions need a fresh-source check");
        require(ArcRoutingLearning.allCurrentClaimsVerified("2,2", 2),
                "Every current research result must pass the source verifier");
        require(!ArcRoutingLearning.allCurrentClaimsVerified("2,1", 2)
                        && !ArcRoutingLearning.allCurrentClaimsVerified("NA", 2)
                        && !ArcRoutingLearning.allCurrentClaimsVerified(null, 2),
                "Partial or unavailable verification must not authorize a current factual answer");
        require(ArcRoutingLearning.mayPublishCurrentAnswer(prompt, currentPair(), "2,2"),
                "A fully source-verified current answer may be published");
        require(!ArcRoutingLearning.mayPublishCurrentAnswer(prompt, currentPair(), "2,0")
                        && !ArcRoutingLearning.mayPublishCurrentAnswer(prompt, currentPair(), "NA"),
                "A contradicted or unverified current answer must be withheld");
        ArcRoutingLearning memory = new ArcRoutingLearning();
        String grade = memory.learn(prompt, currentPair(), ignored -> "2,0", NOW);
        require("2,0".equals(grade), "The app must retain the verifier's grade for the final-answer gate");
    }

    private static void persistsAndAdaptsToNewEvidence() {
        ArcRoutingLearning memory = new ArcRoutingLearning();
        for (int i = 0; i < 3; i++) memory.learn(TECH, pair(), ignored -> "0,2", NOW + i);
        memory = ArcRoutingLearning.restore(memory.snapshot());
        require(memory.hint(TECH, WEB, NOW + 3).contains("prefer boris_lookup"), "Preference must survive process restart");
        for (int i = 3; i < 15; i++) memory.learn(TECH, pair(), ignored -> "2,0", NOW + i);
        require(memory.hint(TECH, WEB, NOW + 15).contains("prefer arc_web"), "Recent evidence should reverse an outdated preference");
        require(memory.hint(TECH, WEB, NOW + 31L * 86_400_000L).isEmpty(), "Old samples must expire");
    }

    private static void periodicallyReconsidersTheOtherRoute() {
        ArcRoutingLearning memory = new ArcRoutingLearning();
        for (int i = 0; i < 3; i++) memory.learn(TECH, pair(), ignored -> "2,0", NOW + i);
        long later = NOW + 8L * 86_400_000L;
        memory.learn(TECH, List.of(pair().get(0)), ignored -> "2", later);
        String hint = memory.hint(TECH, WEB, later);
        require(hint.contains("consider boris_lookup") && hint.contains("Do not make an extra call"),
                "Revisit a stale alternative on an eligible request, without adding a tool call");
        memory.learn(TECH, List.of(pair().get(1)), ignored -> "0", later + 1);
        require(memory.hint(TECH, WEB, later + 1).contains("prefer arc_web"), "A new sample refreshes the comparison");
    }

    private static void rejectsBadGradesAndKeepsSensitiveTextOut() {
        ArcRoutingLearning memory = new ArcRoutingLearning();
        memory.learn(TECH, pair(), ignored -> "2,9", NOW);
        memory.learn(TECH, pair(), ignored -> "2", NOW);
        memory.learn(TECH, pair(), ignored -> { throw new IllegalStateException("offline"); }, NOW);
        memory.learn(TECH, List.of(result(Tool.ARC_WEB, State.TIMED_OUT, "failed")), ignored -> {
            throw new AssertionError("Failures aren't answer-quality grades");
        }, NOW);
        memory.learn("Check my inbox", pair(), ignored -> { throw new AssertionError("Private request graded"); }, NOW);
        memory.learn(TECH, List.of(result(Tool.ARC_WEB, State.COMPLETED, "Contact someone@example.test")),
                ignored -> { throw new AssertionError("Sensitive reply graded"); }, NOW);
        require(memory.snapshot().isEmpty(), "Malformed grades, errors, and private turns must not change memory");
        memory.learn(TECH, pair(), ignored -> "2,0", NOW);
        require(!memory.snapshot().contains("private fixture") && !memory.snapshot().contains("Python"), "Store only scores and categories");
        require(ArcRoutingLearning.restore("invalid\n" + memory.snapshot()).snapshot().equals(memory.snapshot()), "Skip malformed saved rows");
    }

    private static List<ArcHarness.Result> pair() {
        return List.of(result(Tool.ARC_WEB, State.COMPLETED, "First answer"), result(Tool.BORIS_LOOKUP, State.COMPLETED, "Second answer; private fixture"));
    }

    private static List<ArcHarness.Result> currentPair() {
        String query = "latest Python release today";
        return List.of(new ArcHarness.Result(new ArcHarness.Call("web", Tool.ARC_WEB.id, query), Tool.ARC_WEB,
                        Update.of(State.COMPLETED, "First current answer")),
                new ArcHarness.Result(new ArcHarness.Call("boris", Tool.BORIS_LOOKUP.id, query), Tool.BORIS_LOOKUP,
                        Update.of(State.COMPLETED, "Second current answer")));
    }

    private static ArcHarness.Result result(Tool tool, State state, String text) {
        return new ArcHarness.Result(new ArcHarness.Call(tool.id, tool.id, "Python documentation"), tool,
                Update.problem(state, "", text, Cause.UNKNOWN));
    }

    private static void require(boolean ok, String explanation) {
        if (!ok) throw new AssertionError(explanation);
    }
}
