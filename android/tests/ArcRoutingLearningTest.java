package dev.horizon.voice;

import java.util.List;

import static dev.horizon.voice.ArcHarness.Tool;
import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

public final class ArcRoutingLearningTest {
    private static final long NOW = 1_800_000_000_000L;
    private static final String TECH = "Where is the documentation for Python?";

    public static void main(String[] args) {
        noArcWebToolExists();
        scoresBorisAnswersRatherThanDelivery();
        keepsCurrentResearchSeparateFromTechnicalTopics();
        currentAnswerNeedsSupportedEvidence();
        everydayTodayQuestionsDoNotOpenTheEvidenceGate();
        citedDatedAnswerIsNotFailedForUnopenableLinks();
        persistsBoundedBorisQualityGrades();
        rejectsBadGradesAndSensitiveText();
        System.out.println("Boris research quality tests passed");
    }

    private static void everydayTodayQuestionsDoNotOpenTheEvidenceGate() {
        for (String everyday : List.of("what should I cook today", "what could we eat for dinner today", "what can I bake today",
                "what should I cook today for dinner", "what should I cook for dinner today", "what shall we drink for supper today", "what day is it today",
                "what's today's date", "what is the date today", "what's the date today", "What’s today’s date?",
                "Hey Arc, what should I cook today? I have chicken.", "What should I cook today?\nI have chicken.")) {
            require(!ArcRoutingLearning.needsCurrentEvidence(everyday), "Everyday wording is exempt: " + everyday);
        }
        for (String current : List.of("is the Louvre open today", "who is the current governor of California",
                "what should I cook today and is the Louvre open today", "what's the weather in Chicago",
                "what should I make of the Nvidia results today", "what should I cook today given the latest food recalls",
                "What can I do today in Paris?", "What should I eat today at restaurants that are open in Paris?",
                "What should I cook today? Is the Louvre open today?",
                "What should I eat today\nat restaurants that are open in Paris?",
                "What should I eat today... at restaurants that are open in Paris?",
                "What should I eat today… at restaurants that are open in Paris?")) {
            require(ArcRoutingLearning.needsCurrentEvidence(current), "Current facts remain gated: " + current);
        }
    }

    private static void noArcWebToolExists() {
        for (Tool tool : Tool.values()) require(!"arc_web".equals(tool.id), "Arc Web tool must be removed");
        require(Tool.named("arc_web") == null, "Arc Web must not be exposed to the planner");
    }

    private static void scoresBorisAnswersRatherThanDelivery() {
        ArcRoutingLearning memory = new ArcRoutingLearning();
        memory.learn(TECH, List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, "A relevant answer and source"),
                result(Tool.HERMES_HEALTH, State.COMPLETED, "Do not send laptop temperature to evaluator")), answers -> {
            require(answers.size() == 1 && answers.get(0).tool == Tool.BORIS_LOOKUP,
                    "Only completed Boris research reaches the grader");
            return "2";
        }, NOW);
        String summary = memory.summary(NOW);
        require(summary.contains("Boris 1 graded answers") && summary.contains("no alternate route")
                        && !summary.toLowerCase().contains("arc web"),
                "Scores describe Boris quality and must not imply route comparison");
    }

    private static void keepsCurrentResearchSeparateFromTechnicalTopics() {
        ArcRoutingLearning memory = new ArcRoutingLearning();
        memory.learn(TECH, List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, "Python docs")), ignored -> "2", NOW);
        memory.learn("What is the latest Python release today?",
                List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, "Current release with dated evidence")), ignored -> "2", NOW + 1);
        String summary = memory.summary(NOW + 2);
        require(summary.contains("- current:") && summary.contains("- technical:"),
                "Current research must retain a separate topic bucket");
    }

    private static void currentAnswerNeedsSupportedEvidence() {
        String prompt = "What is the latest Python release today?";
        List<ArcHarness.Result> answer = List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED,
                "Release claim with a dated source citation"));
        require(ArcRoutingLearning.isCurrentResearch(prompt), "Latest-version questions need evidence assessment");
        require(ArcRoutingLearning.allCurrentClaimsSupported("2", 1), "A supported answer may pass the evidence gate");
        require(!ArcRoutingLearning.allCurrentClaimsSupported("1", 1)
                        && !ArcRoutingLearning.allCurrentClaimsSupported("NA", 1)
                        && !ArcRoutingLearning.allCurrentClaimsSupported(null, 1),
                "Weak or unavailable evidence must not pass");
        require(ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, answer, "2"),
                "A sufficiently supported current answer may be published");
        require(!ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, answer, "NA"),
                "An unassessed current answer must be withheld");
        require(!ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, List.of(), "2"),
                "A current answer without a completed Boris result must be withheld");
    }

    private static void persistsBoundedBorisQualityGrades() {
        ArcRoutingLearning memory = new ArcRoutingLearning();
        for (int i = 0; i < 15; i++) {
            memory.learn(TECH, List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, "Public answer")), ignored -> "2", NOW + i);
        }
        ArcRoutingLearning restored = ArcRoutingLearning.restore(memory.snapshot());
        require(restored.summary(NOW + 20).contains("Boris 12 graded answers"),
                "Keep only a bounded recent set and restore it");
        require(restored.summary(NOW + 31L * 86_400_000L).equals("Arc has no recent Boris research grades yet."),
                "Expired grades must no longer be shown");
        require(ArcRoutingLearning.restore("CURRENT|ARC_WEB|2|" + NOW).snapshot().isEmpty(),
                "Retired Arc Web scores must not be restored");
    }

    private static void rejectsBadGradesAndSensitiveText() {
        ArcRoutingLearning memory = new ArcRoutingLearning();
        memory.learn(TECH, List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, "Public answer")), ignored -> "2,9", NOW);
        memory.learn(TECH, List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, "Public answer")), ignored -> "NA", NOW);
        memory.learn(TECH, List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, "Public answer")), ignored -> {
            throw new IllegalStateException("offline");
        }, NOW);
        memory.learn("Check my inbox", List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, "Public answer")),
                ignored -> { throw new AssertionError("Private request graded"); }, NOW);
        memory.learn(TECH, List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, "Contact someone@example.test")),
                ignored -> { throw new AssertionError("Sensitive reply graded"); }, NOW);
        require(memory.snapshot().isEmpty(), "Malformed grades, errors, and sensitive turns must not change memory");
    }

    private static void citedDatedAnswerIsNotFailedForUnopenableLinks() {
        String prompt = "Look up latest official Python version today";
        String slack = "Python 3.15.3 is the latest stable release as of December 12, 2026. It was released on December 8, 2026. "
                + "<https://www.python.org/downloads/release/python-3153/|Official Python release page>";
        List<ArcHarness.Result> cited = List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED, slack));
        require(ArcRoutingLearning.citesDatedSource(slack), "A Slack-linked answer with a date cites a dated source");
        require(ArcRoutingLearning.citesDatedSource("Per [python.org](https://python.org) on 2026-12-08, 3.15.3."),
                "Markdown links and ISO dates count");
        require(ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, cited, "1"),
                "A relevant answer the grader couldn't confirm still passes when it cites a dated source");
        require(ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, cited, "2"), "A 2 still passes");
        require(!ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, cited, "0"), "An unusable answer still fails");
        require(!ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, cited, "NA"), "A declined grade still fails");
        List<ArcHarness.Result> undated = List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED,
                "Python 3.15.3 is the latest. <https://www.python.org/downloads/|Downloads>"));
        require(!ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, undated, "1"), "A 1 without a date still fails");
        List<ArcHarness.Result> unlinked = List.of(result(Tool.BORIS_LOOKUP, State.COMPLETED,
                "Python 3.15.3 came out on December 8, 2026, according to the release notes."));
        require(!ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, unlinked, "1"), "A 1 without a link still fails");
        require(!ArcRoutingLearning.citesDatedSource("The market 5 index is up. https://example.com"),
                "Words that start like a month aren't dates");
    }

    private static ArcHarness.Result result(Tool tool, State state, String text) {
        return new ArcHarness.Result(new ArcHarness.Call(tool.id, tool.id, "Python documentation"), tool,
                Update.problem(state, "", text, Cause.UNKNOWN));
    }

    private static void require(boolean ok, String explanation) {
        if (!ok) throw new AssertionError(explanation);
    }
}
