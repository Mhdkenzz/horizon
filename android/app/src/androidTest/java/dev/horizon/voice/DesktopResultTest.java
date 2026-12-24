package dev.horizon.voice;

import android.test.AndroidTestCase;

import org.json.JSONArray;
import org.json.JSONObject;

import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.State;

public final class DesktopResultTest extends AndroidTestCase {
    private static final String TASK_ID = "1234567890.001";

    public void testDesktopMismatchAndUnstructuredClaimAreNotCompletion() throws Exception {
        ArcOrchestrator.Update mismatch = DesktopResult.observed(TASK_ID, placement("eDP-1"), windowJob().request);
        assertEquals(State.FAILED, mismatch.state);
        assertTrue(mismatch.detail.contains("eDP-1"));
        assertTrue(mismatch.detail.contains("Requested: HDMI-1"));
        ArcOrchestrator.Update malformed = DesktopResult.observed(TASK_ID, "Done.", windowJob().request);
        assertEquals(State.FAILED, malformed.state);
        assertEquals(Cause.INVALID_RESULT, malformed.cause);
        assertEquals("Hermes didn't return a verifiable final window layout. Check the laptop before retrying.", malformed.detail);
        assertEquals(State.FAILED, DesktopResult.observed(TASK_ID, placement("HDMI-1"),
                "Move Cloudroom to HDMI-2").state);
        assertEquals(State.FAILED, DesktopResult.observed(TASK_ID, placement("HDMI-1"),
                "Move Cloudroom to HDMI-1; move ChatGPT to eDP-1").state);
    }

    public void testUnmatchedAppWordingStillShowsTheReportedLayout() throws Exception {
        String evidence = placement("HDMI-1").replace("Cloudroom", "Visual Studio Code");
        ArcOrchestrator.Update result = DesktopResult.observed(TASK_ID, evidence, "Move VS Code to HDMI-1");
        assertEquals(State.FAILED, result.state);
        assertEquals(Cause.INVALID_RESULT, result.cause);
        assertEquals("Hermes reported this layout, but Arc couldn't match it to your request. Check the laptop:\n"
                + "Visual Studio Code is on HDMI-1 (windowed).", result.detail);
    }

    public void testDesktopAppResultMustMatchTheRequestedApp() {
        ArcOrchestrator.Job job = ArcOrchestrator.plan("Open Calculator on my laptop").jobs.get(0);
        assertEquals(State.COMPLETED, DesktopResult.observedDesktop(TASK_ID,
                "{\"status\":\"app_visible\",\"app\":\"Calculator\"}", job).state);
        assertEquals(State.FAILED, DesktopResult.observedDesktop(TASK_ID,
                "{\"status\":\"app_visible\",\"app\":\"Notes\"}", job).state);
    }

    public void testPlacementFieldsMustBeJsonStrings() throws Exception {
        for (String key : new String[]{"app", "target_display", "actual_display", "target_mode", "actual_mode"}) {
            for (Object value : new Object[]{JSONObject.NULL, true, 1}) {
                JSONObject result = new JSONObject(placement("HDMI-1"));
                result.getJSONArray("placements").getJSONObject(0).put(key, value);
                assertEquals(key, Cause.INVALID_RESULT, DesktopResult.observed(TASK_ID, result.toString(), windowJob().request).cause);
            }
        }
    }

    private static ArcOrchestrator.Job windowJob() {
        return new ArcOrchestrator.Job(ArcOrchestrator.Capability.WINDOWS, "Move Cloudroom to HDMI-1 in windowed mode");
    }

    private static String placement(String actual) throws Exception {
        return new JSONObject().put("status", "observed").put("placements", new JSONArray().put(
                new JSONObject().put("app", "Cloudroom").put("target_display", "HDMI-1").put("actual_display", actual)
                        .put("target_mode", "windowed").put("actual_mode", "windowed"))).toString();
    }
}
