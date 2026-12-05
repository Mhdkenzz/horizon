package dev.horizon.voice;

import android.test.AndroidTestCase;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicLong;

import static dev.horizon.voice.ArcOrchestrator.State;

public final class HermesTaskClientTest extends AndroidTestCase {
    private static final String RUN_ID = "run_fixture";
    private static final String RUN = "/v1/runs/" + RUN_ID;

    public void testReceiptBeforeAcknowledgementAndVerifiedCompletion() throws Exception {
        ArcOrchestrator.Job job = windowJob();
        List<State> events = new ArrayList<>();
        AtomicLong time = new AtomicLong();
        HermesTaskClient client = new HermesTaskClient((path, body, idempotency, timeout) -> {
            if ("/v1/runs".equals(path)) {
                assertTrue(events.isEmpty());
                assertEquals(job.id, idempotency);
                assertEquals(job.request, body.getString("input"));
                return status("started");
            }
            assertEquals(RUN, path);
            assertNull(body);
            return time.get() == 0 ? status("running") : status("completed").put("output", placement("HDMI-1"));
        }, time::get, time::incrementAndGet);
        ArcOrchestrator.Update result = client.run(job, update -> events.add(update.state), () -> false);
        assertEquals(Arrays.asList(State.ACCEPTED, State.RUNNING), events);
        assertEquals(State.COMPLETED, result.state);
        assertTrue(result.detail.contains("Cloudroom is on HDMI-1"));
    }

    public void testPostWithoutRunIdIsNotAnAcknowledgement() throws Exception {
        HermesTaskClient client = new HermesTaskClient((path, body, idempotency, timeout) -> new JSONObject(),
                () -> 0L, () -> fail("Must not poll without a run ID"));
        assertEquals(State.FAILED, client.run(windowJob(), update -> fail("No acknowledgement without a run ID"), () -> false).state);
    }

    public void testTimeoutRequestsStopAndWaitsForConfirmation() throws Exception {
        List<String> calls = new ArrayList<>();
        AtomicLong time = new AtomicLong();
        AtomicBoolean stopping = new AtomicBoolean();
        HermesTaskClient client = new HermesTaskClient((path, body, idempotency, timeout) -> {
            calls.add(path);
            if ("/v1/runs".equals(path)) return status("started");
            if ((RUN + "/stop").equals(path)) {
                stopping.set(true);
                return status("stopping");
            }
            return status(stopping.get() ? "cancelled" : "running");
        }, time::get, () -> time.addAndGet(windowJob().timeoutMs));
        ArcOrchestrator.Update result = client.run(windowJob(), update -> { }, () -> false);
        assertEquals(Arrays.asList("/v1/runs", RUN, RUN + "/stop", RUN), calls);
        assertEquals(State.TIMED_OUT, result.state);
        assertTrue(result.detail.contains("confirmed it stopped"));
    }

    public void testDesktopMismatchAndUnstructuredClaimAreNotCompletion() throws Exception {
        ArcOrchestrator.Update mismatch = HermesTaskClient.observed(RUN_ID, placement("eDP-1"), windowJob().request);
        assertEquals(State.FAILED, mismatch.state);
        assertTrue(mismatch.detail.contains("eDP-1"));
        assertTrue(mismatch.detail.contains("Requested: HDMI-1"));
        assertEquals(State.FAILED, HermesTaskClient.observed(RUN_ID, "Done.", windowJob().request).state);
        assertEquals(State.FAILED, HermesTaskClient.observed(RUN_ID, placement("HDMI-1"),
                "Move Cloudroom to HDMI-2").state);
        assertEquals(State.FAILED, HermesTaskClient.observed(RUN_ID, placement("HDMI-1"),
                "Move Cloudroom to HDMI-1; move ChatGPT to eDP-1").state);
    }

    public void testGatewayBaseValidationKeepsCredentialsOffUntrustedSchemes() {
        assertTrue(HermesTaskClient.validBase("https://laptop.example/p/arc-desktop"));
        assertFalse(HermesTaskClient.validBase("http://laptop.example"));
        assertFalse(HermesTaskClient.validBase("https://user@laptop.example"));
        assertFalse(HermesTaskClient.validBase("https://laptop.example/p/a/../x"));
        assertFalse(HermesTaskClient.validBase("https://laptop.example?data=1"));
    }

    public void testDesktopAppHandoffOnlySendsTheAppName() throws Exception {
        ArcOrchestrator.Job job = ArcOrchestrator.plan("Open Calculator on my laptop").jobs.get(0);
        HermesTaskClient client = new HermesTaskClient((path, body, idempotency, timeout) -> {
            if ("/v1/runs".equals(path)) {
                JSONObject input = new JSONObject(body.getString("input"));
                assertEquals(1, input.length());
                assertEquals("Calculator", input.getString("app"));
                assertEquals(job.id, idempotency);
                return status("started");
            }
            return status("completed").put("output", "{\"status\":\"app_visible\",\"app\":\"Calculator\"}");
        }, () -> 0L, () -> fail("Fixture should complete on its first poll"));
        assertEquals(State.COMPLETED, client.run(job, update -> { }, () -> false).state);
        assertEquals(State.FAILED, HermesTaskClient.observedDesktop(RUN_ID,
                "{\"status\":\"app_visible\",\"app\":\"Notes\"}", job).state);
    }

    public void testPendingClarifyIsNotAResult() throws Exception {
        HermesTaskClient client = new HermesTaskClient((path, body, idempotency, timeout) ->
                "/v1/runs".equals(path) ? status("started") : status("running").put("pending_controls",
                        new JSONArray().put(new JSONObject().put("kind", "clarify"))),
                () -> 0L, () -> fail("Stop polling when the gateway asks for input"));
        ArcOrchestrator.Update result = client.run(windowJob(), update -> { }, () -> false);
        assertEquals(State.BLOCKED, result.state);
        assertTrue(result.needsClarification);
    }

    private static ArcOrchestrator.Job windowJob() {
        return new ArcOrchestrator.Job(ArcOrchestrator.Capability.WINDOWS, "Move Cloudroom to HDMI-1 in windowed mode");
    }

    private static JSONObject status(String state) throws Exception {
        return new JSONObject().put("run_id", RUN_ID).put("status", state);
    }

    private static String placement(String actual) throws Exception {
        return new JSONObject().put("status", "observed").put("placements", new JSONArray().put(
                new JSONObject().put("app", "Cloudroom").put("target_display", "HDMI-1").put("actual_display", actual)
                        .put("target_mode", "windowed").put("actual_mode", "windowed"))).toString();
    }
}
