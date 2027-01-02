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
                assertTrue(body.getJSONObject("provider").getBoolean("require_parameters"));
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

    public void testTheModelKnowsTheDate() throws Exception {
        OpenRouterClient.planner(body -> {
            String policy = body.getJSONArray("messages").getJSONObject(0).getString("content");
            String year = String.valueOf(java.time.LocalDate.now().getYear());
            assertTrue(policy, policy.startsWith("You are Arc. It is ") && policy.substring(0, 100).contains(year));
            assertTrue(policy, policy.contains("require Boris to provide cited source evidence with relevant dates"));
            assertTrue(policy, policy.contains("Use only words from the current user message in query arguments"));
            return new JSONObject().put("content", "Hi.");
        }, "test-model", "Hello", null, Collections.emptySet(), "").decide(Collections.emptyList());
    }

    public void testPlannerClockRefreshesBeforeEachRequest() throws Exception {
        JSONArray messages = new JSONArray().put(new JSONObject().put("role", "system")
                .put("content", "You are Arc. It is old. Work out dates and times elsewhere from that. Rest."));
        OpenRouterClient.refreshClock(messages, java.time.ZonedDateTime.of(2026, 1, 2, 9, 5, 0, 0, java.time.ZoneId.of("Europe/Paris")));
        String first = messages.getJSONObject(0).getString("content");
        OpenRouterClient.refreshClock(messages, java.time.ZonedDateTime.of(2026, 1, 2, 9, 6, 0, 0, java.time.ZoneId.of("Europe/Paris")));
        String second = messages.getJSONObject(0).getString("content");
        assertTrue(first.contains("09:05") && second.contains("09:06"));
        assertTrue(second.endsWith("Rest."));
    }

    public void testABusyModelIsAskedOnceMore() throws Exception {
        for (Exception busy : new Exception[]{new OpenRouterClient.Rejected(408), new OpenRouterClient.Rejected(429),
                new OpenRouterClient.Rejected(503), new java.net.SocketException("reset"), new java.net.ProtocolException("unexpected end of stream"),
                new java.io.IOException("wrapped", new java.io.EOFException("truncated"))}) {
            AtomicInteger asked = new AtomicInteger();
            JSONObject reply = OpenRouterClient.patiently(body -> {
                if (asked.getAndIncrement() == 0) throw busy;
                return new JSONObject().put("content", "Hi.");
            }, new JSONObject(), 1);
            assertEquals("Hi.", reply.getString("content"));
            assertEquals(2, asked.get());
            asked.set(0);
            try {
                OpenRouterClient.patiently(body -> { asked.incrementAndGet(); throw busy; }, new JSONObject(), 1);
                fail("The second failure is reported");
            } catch (Exception failed) { assertSame(busy, failed); }
            assertEquals(2, asked.get());
        }
        AtomicInteger asked = new AtomicInteger();
        try {
            OpenRouterClient.patiently(body -> { asked.incrementAndGet(); throw new OpenRouterClient.Rejected(401); }, new JSONObject(), 1);
            fail("A wrong key is reported at once");
        } catch (OpenRouterClient.Rejected refused) { assertEquals(1, asked.get()); }
        AtomicInteger noTime = new AtomicInteger();
        OpenRouterClient.Rejected original = new OpenRouterClient.Rejected(429);
        try {
            OpenRouterClient.patiently((body, deadline) -> { noTime.incrementAndGet(); throw original; }, new JSONObject(), 50, 20);
            fail("No retry starts when the pause exceeds the remaining deadline");
        } catch (OpenRouterClient.Rejected failed) { assertSame(original, failed); }
        assertEquals(1, noTime.get());
        try {
            OpenRouterClient.patiently((body, deadline) -> { throw new AssertionError("No attempt should start"); }, new JSONObject(), 1, 0);
            fail("An expired deadline reports an IOException");
        } catch (java.io.IOException expired) { assertEquals("OpenRouter request deadline exceeded", expired.getMessage()); }
        OpenRouterClient.Rejected latest = new OpenRouterClient.Rejected(429);
        AtomicInteger failures = new AtomicInteger();
        try {
            OpenRouterClient.patiently((body, deadline) -> {
                if (failures.getAndIncrement() == 0) throw new OpenRouterClient.Rejected(400);
                throw latest;
            }, new JSONObject().put("reasoning", new JSONObject()), 150, 100);
            fail("The latest failure is reported when there is no room for a pause");
        } catch (OpenRouterClient.Rejected failed) { assertSame(latest, failed); }
        assertEquals(2, failures.get());
        Thread.currentThread().interrupt();
        try {
            OpenRouterClient.patiently(body -> new JSONObject(), new JSONObject(), 1);
            fail("An interrupted planner does not start");
        } catch (InterruptedException expected) { assertTrue(Thread.currentThread().isInterrupted()); }
        finally { Thread.interrupted(); }
        assertEquals("Hi.", OpenRouterClient.patiently(body -> {
            if (body.has("reasoning")) throw new OpenRouterClient.Rejected(400);
            return new JSONObject().put("content", "Hi.");
        }, new JSONObject().put("reasoning", new JSONObject()), 1).getString("content"));
    }

    public void testAppNotesComeBeforeTheConversation() throws Exception {
        OpenRouterClient.planner(body -> {
            JSONArray messages = body.getJSONArray("messages");
            assertTrue(messages.getJSONObject(1).getString("content").contains("Hermes notes"));
            assertEquals("which of those is biggest", messages.getJSONObject(messages.length() - 1).getString("content"));
            return new JSONObject().put("content", "The first.");
        }, "test-model", "which of those is biggest", null, Collections.emptySet(), "Hermes notes").decide(Collections.emptyList());
    }

    public void testPlannerWithoutToolsOmitsToolParameters() throws Exception {
        ArcHarness.Planner planner = OpenRouterClient.planner(body -> {
            assertFalse(body.has("tools"));
            assertFalse(body.has("provider"));
            return new JSONObject().put("content", "Direct answer.");
        }, "test-model", "A question", null, Collections.emptySet(), "");
        assertEquals("Direct answer.", planner.decide(Collections.emptyList()).answer);
    }

    public void testDeepToolArgumentsAreInvalid() throws Exception {
        StringBuilder arguments = new StringBuilder("{\"nested\":");
        for (int i = 0; i < 20_000; i++) arguments.append('[');
        arguments.append('0');
        for (int i = 0; i < 20_000; i++) arguments.append(']');
        arguments.append('}');
        ArcHarness.Planner planner = OpenRouterClient.planner(body -> new JSONObject().put("tool_calls", new JSONArray()
                        .put(call("hermes", "hermes_specs", arguments.toString()))), "test-model", "Read my laptop specs",
                null, EnumSet.of(ArcHarness.Tool.HERMES_SPECS), "");
        ArcHarness.Step step = planner.decide(Collections.emptyList());
        assertEquals(1, step.calls.size());
        assertEquals("", step.calls.get(0).tool);
    }

    public void testArgumentsForAToolWithoutAnyAreDropped() throws Exception {
        for (String sent : new String[]{"", "{}", "{\"request\":\"open a terminal\"}"}) {
            ArcHarness.Planner planner = OpenRouterClient.planner(body -> new JSONObject().put("tool_calls", new JSONArray()
                            .put(call("health", "hermes_health", sent))), "test-model", "What is my laptop temperature right now",
                    null, EnumSet.of(ArcHarness.Tool.HERMES_HEALTH), "");
            ArcHarness.Call step = planner.decide(Collections.emptyList()).calls.get(0);
            assertEquals("hermes_health", step.tool);
            assertEquals("", step.input);
        }
    }

    public void testOnlySpokenTurnsSkipReasoning() throws Exception {
        for (String style : new String[]{"", ArcVoiceChat.STYLE}) {
            ArcHarness.Planner planner = OpenRouterClient.planner(body -> {
                assertEquals(!style.isEmpty(), body.has("reasoning"));
                return new JSONObject().put("content", "Hi.");
            }, "test-model", "Hello", null, Collections.emptySet(), "", style);
            assertEquals("Hi.", planner.decide(Collections.emptyList()).answer);
        }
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

    public void testResearchGradeUsesBorisAnswerWithoutWebTools() throws Exception {
        String query = "Python documentation";
        String prompt = "Where is the Python documentation?";
        long now = 1_800_000_000_000L;
        ArcRoutingLearning learning = new ArcRoutingLearning();
        EnumSet<ArcHarness.Tool> tools = EnumSet.of(ArcHarness.Tool.BORIS_LOOKUP);
        ArcHarness.Result result = new ArcHarness.Result(new ArcHarness.Call("test-call", "boris_lookup", query),
                ArcHarness.Tool.BORIS_LOOKUP, Update.of(State.COMPLETED, "Test public answer with cited evidence"));
        for (int i = 0; i < 3; i++) {
            learning.learn(prompt, Collections.singletonList(result), answers -> OpenRouterClient.gradeResearch(body -> {
                assertFalse(body.has("tools"));
                JSONArray messages = body.getJSONArray("messages");
                String policy = messages.getJSONObject(0).getString("content");
                assertTrue(policy.contains("You cannot open links"));
                JSONArray candidates = new JSONArray(messages.getJSONObject(1).getString("content"));
                JSONObject answer = candidates.getJSONObject(0);
                assertEquals(query, answer.getString("question"));
                assertEquals("Test public answer with cited evidence", answer.getString("answer"));
                return new JSONObject().put("content", "2");
            }, "test-model", answers), now + i);
        }
        ArcHarness.Planner planner = OpenRouterClient.planner(body -> {
            JSONArray messages = body.getJSONArray("messages");
            assertFalse(messages.getJSONObject(0).getString("content").contains("prefer arc_web"));
            assertEquals(1, body.getJSONArray("tools").length());
            assertEquals("boris_lookup", body.getJSONArray("tools").getJSONObject(0)
                    .getJSONObject("function").getString("name"));
            return new JSONObject().put("content", "Use Boris.");
        }, "test-model", prompt, null, tools, "");
        assertEquals("Use Boris.", planner.decide(Collections.emptyList()).answer);
    }

    public void testCurrentResearchGradeNeverSearchesOpenRouter() throws Exception {
        ArcHarness.Result answer = new ArcHarness.Result(
                new ArcHarness.Call("current", ArcHarness.Tool.BORIS_LOOKUP.id, "latest Python release today"),
                ArcHarness.Tool.BORIS_LOOKUP, Update.of(State.COMPLETED,
                "Python 3.15.3 is the latest release. [Release page](https://www.python.org/downloads/release/python-3153/)"));
        String grade = OpenRouterClient.gradeResearch(body -> {
            assertFalse(body.has("tools"));
            String policy = body.getJSONArray("messages").getJSONObject(0).getString("content");
            assertTrue(policy.contains("You cannot open links"));
            assertFalse(policy.contains("web_search"));
            assertFalse(policy.contains("web_fetch"));
            return new JSONObject().put("content", "NA");
        }, "test-model", Collections.singletonList(answer));
        assertEquals("NA", grade);
    }

    private static JSONObject call(String id, String name, String args) throws Exception {
        return new JSONObject().put("id", id).put("type", "function")
                .put("function", new JSONObject().put("name", name).put("arguments", args));
    }
}
