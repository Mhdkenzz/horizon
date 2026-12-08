package dev.horizon.voice;

import android.test.AndroidTestCase;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.EnumSet;
import java.util.Collections;
import java.util.concurrent.atomic.AtomicInteger;

import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

public final class ArcPlannerTest extends AndroidTestCase {
    public void testCorrelatedResultsAndFailureEvidenceReturnToModel() throws Exception {
        String prompt = "What's the best 1B model and can I run it on my laptop?";
        EnumSet<ArcHarness.Tool> available = EnumSet.of(ArcHarness.Tool.BORIS_LOOKUP, ArcHarness.Tool.HERMES_SPECS);
        AtomicInteger requests = new AtomicInteger();
        ArcHarness.Planner planner = OpenRouterClient.planner(body -> {
            JSONArray messages = body.getJSONArray("messages");
            String policy = messages.getJSONObject(0).getString("content");
            assertTrue(policy.contains("Never claim sources agree without source-backed evidence"));
            if (requests.getAndIncrement() == 0) {
                assertEquals(2, body.getJSONArray("tools").length());
                return new JSONObject().put("role", "assistant").put("tool_calls", new JSONArray()
                        .put(call("boris", "boris_lookup", "{\"request\":\"best 1B model\"}"))
                        .put(call("hermes", "hermes_specs", "{}")));
            }
            JSONObject web = messages.getJSONObject(messages.length() - 2);
            JSONObject laptop = messages.getJSONObject(messages.length() - 1);
            assertEquals("tool", web.getString("role"));
            assertEquals("boris", web.getString("tool_call_id"));
            assertTrue(web.getString("content").contains("model findings"));
            assertEquals("hermes", laptop.getString("tool_call_id"));
            JSONObject error = new JSONObject(laptop.getString("content"));
            assertEquals("TIMED_OUT", error.getString("state"));
            assertEquals("NO_ACK", error.getString("cause"));
            assertTrue(error.getString("next_check").contains("original Slack task"));
            return new JSONObject().put("role", "assistant").put("content", "I found a candidate, but couldn't confirm laptop fit.");
        }, "test-model", prompt, null, available, "No saved specs.");
        String answer = ArcHarness.run(prompt, available, planner, (tool, input) -> tool == ArcHarness.Tool.BORIS_LOOKUP
                ? Update.of(State.COMPLETED, "model findings")
                : Update.problem(State.TIMED_OUT, "42.01", "No acknowledgment", Cause.NO_ACK), () -> false);
        assertEquals(2, requests.get());
        assertTrue(answer.contains("couldn't confirm"));
    }

    public void testHardwareReplyRequiresTypedEvidence() {
        String observed = "{\"status\":\"laptop_health\",\"reachable\":true,\"cpu_c\":75}";
        Update valid = DesktopResult.laptop("42.01", observed, ArcOrchestrator.Capability.LAPTOP_HEALTH);
        assertEquals(State.COMPLETED, valid.state);
        assertTrue(valid.detail.contains("75.0"));
        Update invalid = DesktopResult.laptop("42.01", observed.replace("75", "\"75\""), ArcOrchestrator.Capability.LAPTOP_HEALTH);
        assertEquals(Cause.INVALID_RESULT, invalid.cause);
        assertTrue(ArcHarness.repairable(ArcHarness.Tool.HERMES_HEALTH, invalid));
    }

    public void testResearchGradeFeedsFuturePlannerWithoutAgentLabels() throws Exception {
        String query = "Python documentation";
        String prompt = "Where is the Python documentation?";
        long now = 1_800_000_000_000L;
        ArcRoutingLearning learning = new ArcRoutingLearning();
        EnumSet<ArcHarness.Tool> tools = EnumSet.of(ArcHarness.Tool.ARC_WEB, ArcHarness.Tool.BORIS_LOOKUP);
        for (ArcHarness.Tool tool : tools) {
            ArcHarness.Result result = new ArcHarness.Result(new ArcHarness.Call("test-call", tool.id, query), tool,
                    Update.of(State.COMPLETED, "Test public answer"));
            for (int i = 0; i < 3; i++) {
                learning.learn(prompt, Collections.singletonList(result), answers -> OpenRouterClient.gradeResearch(body -> {
                    assertFalse(body.has("tools"));
                    JSONArray messages = body.getJSONArray("messages");
                    JSONArray candidates = new JSONArray(messages.getJSONObject(1).getString("content"));
                    JSONObject answer = candidates.getJSONObject(0);
                    assertEquals(2, answer.length());
                    assertEquals(query, answer.getString("question"));
                    assertEquals("Test public answer", answer.getString("answer"));
                    return new JSONObject().put("content", tool == ArcHarness.Tool.BORIS_LOOKUP ? "2" : "0");
                }, "test-model", answers), now + i);
            }
        }
        ArcRoutingLearning restored = ArcRoutingLearning.restore(learning.snapshot());
        ArcHarness.Planner planner = OpenRouterClient.planner(body -> {
            JSONArray messages = body.getJSONArray("messages");
            assertTrue(messages.getJSONObject(1).getString("content").contains("prefer boris_lookup"));
            return new JSONObject().put("content", "Use a source.");
        }, "test-model", prompt, null, tools, restored.hint(prompt, tools, now + 3));
        assertEquals("Use a source.", planner.decide(Collections.emptyList()).answer);
    }

    public void testCurrentResearchGradeUsesIndependentSourceVerification() throws Exception {
        ArcHarness.Result answer = new ArcHarness.Result(
                new ArcHarness.Call("current", ArcHarness.Tool.ARC_WEB.id, "latest Python release today"),
                ArcHarness.Tool.ARC_WEB, Update.of(State.COMPLETED,
                "Python 3.15.3 is the latest release. [Release page](https://www.python.org/downloads/release/python-3153/)"));
        String grade = OpenRouterClient.gradeResearch(body -> {
            JSONArray tools = body.getJSONArray("tools");
            assertEquals(2, tools.length());
            assertEquals("openrouter:web_search", tools.getJSONObject(0).getString("type"));
            assertEquals("openrouter:web_fetch", tools.getJSONObject(1).getString("type"));
            String policy = body.getJSONArray("messages").getJSONObject(0).getString("content");
            assertTrue(policy.contains("first-party source"));
            assertTrue(policy.contains("0 if contradicted"));
            return new JSONObject().put("content", "0");
        }, "test-model", Collections.singletonList(answer));
        assertEquals("0", grade);
    }

    private static JSONObject call(String id, String name, String args) throws Exception {
        return new JSONObject().put("id", id).put("type", "function")
                .put("function", new JSONObject().put("name", name).put("arguments", args));
    }
}
