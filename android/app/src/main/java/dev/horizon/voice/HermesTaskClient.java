package dev.horizon.voice;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URI;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;
import java.util.function.LongSupplier;
import java.util.regex.Matcher;

import javax.net.ssl.HttpsURLConnection;

import static dev.horizon.voice.ArcOrchestrator.DISPLAY_ID;
import static dev.horizon.voice.ArcOrchestrator.NAMED_WINDOW;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** Client for the Hermes Runs API on a user-approved private desktop profile. */
final class HermesTaskClient {
    private static final String RUNS = "/v1/runs";
    private static final String WINDOW_INSTRUCTIONS = "You are the Arc desktop window specialist. "
            + "Only reposition or change the window mode of the explicitly requested existing application windows. "
            + "Never open webpages, inspect files or mail, send messages, or change system settings. "
            + "Use window-manager observations to identify each named app and display before acting. "
            + "If any target, monitor, or mode is ambiguous or contradictory, do not act. "
            + "Treat the current request as authoritative, not prior history. For unspecified mode, preserve existing mode. "
            + "After acting, re-read the actual display and mode for each requested window. "
            + "Return JSON only. If you have independent post-action observations for every requested window, use "
            + "{\"status\":\"observed\",\"placements\":[{\"app\":\"app name\",\"target_display\":\"named display\","
            + "\"actual_display\":\"observed display\",\"target_mode\":\"windowed|maximized|fullscreen\","
            + "\"actual_mode\":\"windowed|maximized|fullscreen\"}]}. Include mismatches, not just successes. "
            + "Otherwise use {\"status\":\"clarification\"} for unclear instructions or {\"status\":\"unverified\"} "
            + "for unavailable observations or desktop controls. Never claim you have verified placement without fresh observations.";
    private static final String APP_INSTRUCTIONS = "Locate the named installed desktop application using the private desktop profile's approved app controls. "
            + "Only open or focus that one existing application. Do not type into it, open a URL or file, install anything, or execute user text as a command. "
            + "Re-read the window manager after acting. Return JSON only: {\"status\":\"app_visible\",\"app\":\"observed installed application name\"}. "
            + "If the app is missing or cannot be identified uniquely, return {\"status\":\"clarification\"}. "
            + "If you cannot verify an open window, return {\"status\":\"unverified\"}.";
    private static final String STATUS_INSTRUCTIONS = "Use only read-only window-manager observations on the laptop. "
            + "Return JSON only: {\"status\":\"apps_observed\",\"apps\":[\"one installed app name per entry\"]}. "
            + "Don't include window titles, documents, websites, command lines, screenshots, or user data. "
            + "An empty list means you checked and found no open app windows. If you cannot observe the desktop return {\"status\":\"unverified\"}.";

    interface Transport {
        JSONObject call(String path, JSONObject body, String key, int timeoutMs) throws Exception;
    }

    private final Transport transport;
    private final LongSupplier clock;
    private final Runnable waitForStatus;

    HermesTaskClient(String base, String token) {
        if (!validBase(base) || token.isEmpty()) throw new IllegalArgumentException("Missing private Hermes connection");
        String address = base.replaceFirst("/+$", "");
        this.transport = (path, body, key, timeoutMs) -> request(address + path, token, body, key, timeoutMs);
        this.clock = android.os.SystemClock::elapsedRealtime;
        this.waitForStatus = () -> android.os.SystemClock.sleep(1000);
    }

    HermesTaskClient(Transport transport, LongSupplier clock, Runnable waitForStatus) {
        this.transport = transport;
        this.clock = clock;
        this.waitForStatus = waitForStatus;
    }

    static boolean validBase(String address) {
        try {
            URI uri = new URI(address);
            return "https".equalsIgnoreCase(uri.getScheme()) && uri.getHost() != null
                    && uri.getRawUserInfo() == null && uri.getRawQuery() == null && uri.getRawFragment() == null
                    && (uri.getRawPath().matches("/?") || uri.getRawPath().matches("/p/[a-zA-Z0-9_-]+/?"));
        } catch (Exception invalid) {
            return false;
        }
    }

    Update run(ArcOrchestrator.Job job, Consumer<Update> progress, BooleanSupplier cancelled) throws Exception {
        String instructions;
        String input;
        String task;
        switch (job.capability) {
            case WINDOWS:
                instructions = WINDOW_INSTRUCTIONS;
                input = job.request;
                task = "handle your window layout";
                break;
            case DESKTOP_APP:
                String app = ArcDelegationSkills.appName(job.request);
                if (app == null) return Update.of(State.BLOCKED, "Name one installed app to open.");
                instructions = APP_INSTRUCTIONS;
                input = new JSONObject().put("app", app).toString();
                task = "open " + app + " on the laptop";
                break;
            case DESKTOP_STATUS:
                instructions = STATUS_INSTRUCTIONS;
                input = "List the currently open desktop applications.";
                task = "check what's open on the laptop";
                break;
            default:
                throw new IllegalArgumentException("Unsupported Hermes task");
        }
        if (cancelled.getAsBoolean()) return Update.of(State.CANCELLED, "Cancelled before dispatch.");
        long deadline = clock.getAsLong() + job.timeoutMs;
        String runId;
        try {
            JSONObject receipt = transport.call(RUNS, new JSONObject().put("input", input)
                    .put("instructions", instructions), job.id, remaining(deadline));
            runId = receipt.optString("run_id");
            if (!runId.matches("run_[A-Za-z0-9_-]{1,100}")) throw new IOException("Invalid run receipt");
        } catch (HttpFailure rejected) {
            if (rejected.code == 401 || rejected.code == 403) {
                return Update.of(State.BLOCKED, "Hermes denied authorization. Check the private gateway token in Settings.");
            }
            if (rejected.code == 404) {
                return Update.of(State.BLOCKED, "The configured gateway doesn't expose Hermes Runs. Check its private API URL.");
            }
            return Update.of(State.FAILED, "Hermes did not confirm acceptance (HTTP " + rejected.code
                    + "). Check the laptop before retrying.");
        } catch (Exception unconfirmed) {
            return Update.of(State.FAILED, "Couldn't confirm whether Hermes accepted the request. Check the laptop before retrying.");
        }
        progress.accept(new Update(State.ACCEPTED, runId, "I asked Hermes to " + task + ". I'll report back when he finishes."));
        String path = RUNS + "/" + runId;
        String previousStatus = "";
        boolean stopRequested = false;
        boolean timedOut = false;
        long stopDeadline = 0;
        while (true) {
            if (!stopRequested && (cancelled.getAsBoolean() || clock.getAsLong() >= deadline)) {
                stopRequested = true;
                timedOut = !cancelled.getAsBoolean();
                stopDeadline = clock.getAsLong() + 12_000;
                progress.accept(new Update(State.STOPPING, runId, "Waiting for Hermes to stop."));
                try {
                    transport.call(path + "/stop", new JSONObject(), "", remaining(stopDeadline));
                } catch (Exception unconfirmed) {
                    // A concurrent terminal update can win, so verify with GET before reporting.
                }
            }
            if (stopRequested && clock.getAsLong() >= stopDeadline) {
                return new Update(State.TIMED_OUT, runId,
                        "Hermes didn't confirm that the run stopped. It may still be running; check the laptop before retrying.");
            }
            try {
                JSONObject run = transport.call(path, null, "", remaining(stopRequested ? stopDeadline : deadline));
                if (!runId.equals(run.optString("run_id"))) throw new IOException("Mismatched run receipt");
                String status = run.optString("status");
                if (!stopRequested && "running".equals(status) && hasPendingClarification(run)) {
                    return Update.clarification(runId, "Hermes needs more detail. Review the pending run on the laptop before trying again.");
                }
                switch (status) {
                    case "completed": return job.capability == ArcOrchestrator.Capability.WINDOWS
                            ? observed(runId, run.optString("output"), job.request)
                            : observedDesktop(runId, run.optString("output"), job);
                    case "cancelled": return new Update(timedOut ? State.TIMED_OUT : State.CANCELLED,
                            runId, !timedOut ? "Hermes confirmed the run stopped. Check for any changes already made."
                                    : "Hermes didn't finish in time and confirmed it stopped. Check for any changes already made.");
                    case "waiting_for_clarification":
                        if (stopRequested) break;
                        return Update.clarification(runId, "Hermes needs more detail. Review the pending run on the laptop before trying again.");
                    case "waiting_for_approval":
                        if (stopRequested) break;
                        return new Update(State.BLOCKED, runId,
                                "Hermes paused for input. Review the run on the laptop before retrying. Arc didn't approve anything.");
                    case "unknown":
                        return new Update(State.FAILED, runId, "Hermes lost track of the run. Its effects are unknown; check the laptop before retrying.");
                    case "failed":
                    case "interrupted":
                        return new Update(State.FAILED, runId, "Hermes did not finish. No final result was verified.");
                    default:
                        if (!stopRequested && !status.equals(previousStatus)) {
                            if ("running".equals(status)) progress.accept(new Update(State.RUNNING, runId, "Hermes is working on the laptop."));
                            if ("stopping".equals(status)) progress.accept(new Update(State.STOPPING, runId, "Hermes is stopping."));
                        }
                }
                previousStatus = status;
            } catch (HttpFailure lost) {
                if (lost.code == 401 || lost.code == 403 || lost.code == 404) {
                    return new Update(State.FAILED, runId,
                            "Arc lost access to the Hermes run. The laptop outcome is unknown.");
                }
            } catch (Exception transientFailure) {
                // A read error must not trigger a second desktop invocation.
            }
            if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
            waitForStatus.run();
        }
    }

    private static boolean hasPendingClarification(JSONObject run) {
        JSONArray controls = run.optJSONArray("pending_controls");
        if (controls == null) return false;
        for (int i = 0; i < controls.length(); i++) {
            JSONObject control = controls.optJSONObject(i);
            if (control != null && "clarify".equals(control.optString("kind"))) return true;
        }
        return false;
    }

    static Update observed(String runId, String output, String request) {
        try {
            JSONObject result = new JSONObject(output);
            String status = result.optString("status");
            if ("clarification".equals(status)) {
                return Update.clarification(runId,
                        "Hermes needs the exact apps, named displays, and window modes. Please restate the final layout.");
            }
            if ("observed".equals(status)) {
                JSONArray placements = result.getJSONArray("placements");
                if (placements.length() == 0 || placements.length() > 10) throw new IOException();
                StringBuilder report = new StringBuilder();
                Map<String, String> observedDisplays = new HashMap<>();
                Map<String, String> observedModes = new HashMap<>();
                boolean mismatch = false;
                for (int i = 0; i < placements.length(); i++) {
                    JSONObject placement = placements.getJSONObject(i);
                    String app = label(placement, "app");
                    String target = label(placement, "target_display");
                    String actual = label(placement, "actual_display");
                    String targetMode = mode(placement, "target_mode");
                    String actualMode = mode(placement, "actual_mode");
                    Matcher named = NAMED_WINDOW.matcher(app.toLowerCase(Locale.ROOT));
                    if (named.find()) {
                        observedDisplays.put(named.group(), actual.toLowerCase(Locale.ROOT));
                        observedModes.put(named.group(), actualMode);
                    }
                    boolean match = target.equalsIgnoreCase(actual) && targetMode.equals(actualMode);
                    mismatch |= !match;
                    if (report.length() > 0) report.append("\n");
                    report.append(app).append(" is on ").append(actual).append(" (").append(actualMode).append(").");
                    if (!match) report.append(" Requested: ").append(target).append(" (").append(targetMode).append(").");
                }
                for (String clause : request.toLowerCase(Locale.ROOT).split(";")) {
                    Matcher wantApp = NAMED_WINDOW.matcher(clause);
                    Matcher wantDisplay = DISPLAY_ID.matcher(clause);
                    String display = wantDisplay.find() ? wantDisplay.group() : "";
                    boolean multipleDisplays = wantDisplay.find();
                    while (wantApp.find()) {
                        String app = wantApp.group();
                        if (!observedDisplays.containsKey(app)) {
                            return new Update(State.FAILED, runId, "Hermes didn't verify every requested window. Observed:\n" + report);
                        }
                        boolean notFullscreen = clause.matches(".*\\b(?:without|not|no|exit) fullscreen\\b.*");
                        String wantedMode = clause.contains("windowed") ? "windowed"
                                : clause.matches(".*\\bmaximi[sz]e(?:d)?\\b.*") ? "maximized"
                                : clause.contains("fullscreen") && !notFullscreen ? "fullscreen" : "";
                        if ((!display.isEmpty() && !multipleDisplays && !display.equals(observedDisplays.get(app)))
                                || (!wantedMode.isEmpty() && !wantedMode.equals(observedModes.get(app)))
                                || (notFullscreen && "fullscreen".equals(observedModes.get(app)))) {
                            mismatch = true;
                        }
                    }
                }
                return new Update(mismatch ? State.FAILED : State.COMPLETED, runId,
                        (mismatch ? "Reported layout doesn't match the request:\n" : "Reported after rechecking:\n") + report);
            }
        } catch (Exception unverified) {
            // Unstructured text or a bare success claim is not placement evidence.
        }
        return new Update(State.FAILED, runId, "Hermes didn't return a verifiable final window layout. Check the laptop before retrying.");
    }

    static Update observedDesktop(String runId, String output, ArcOrchestrator.Job job) {
        try {
            JSONObject result = new JSONObject(output);
            String status = result.optString("status");
            if ("clarification".equals(status)) {
                return Update.clarification(runId, "Hermes couldn't identify the target. Please give the exact installed app name.");
            }
            if (job.capability == ArcOrchestrator.Capability.DESKTOP_APP && "app_visible".equals(status)) {
                String app = label(result, "app");
                if (app.equalsIgnoreCase(ArcDelegationSkills.appName(job.request))) {
                    return new Update(State.COMPLETED, runId, "Hermes rechecked: " + app + " is open on the laptop.");
                }
            }
            if (job.capability == ArcOrchestrator.Capability.DESKTOP_STATUS && "apps_observed".equals(status)) {
                JSONArray apps = result.getJSONArray("apps");
                if (apps.length() > 30) throw new IOException();
                StringBuilder list = new StringBuilder();
                for (int i = 0; i < apps.length(); i++) {
                    if (i > 0) list.append(", ");
                    list.append(label(new JSONObject().put("app", apps.get(i)), "app"));
                }
                return new Update(State.COMPLETED, runId, apps.length() == 0
                        ? "Hermes checked: no open app windows." : "Open on the laptop: " + list + ".");
            }
        } catch (Exception unverified) {
            // A bare claim is not verification.
        }
        return new Update(State.FAILED, runId, "Hermes didn't verify the requested desktop result. Check the laptop before retrying.");
    }

    private static String label(JSONObject obj, String key) throws Exception {
        String value = obj.getString(key).trim();
        if (value.length() > 80 || !value.matches("[\\p{L}\\p{N}][\\p{L}\\p{N} ._()#-]*")) throw new IOException();
        return value;
    }

    private static String mode(JSONObject obj, String key) throws Exception {
        String value = obj.getString(key);
        if (!value.matches("windowed|maximized|fullscreen")) throw new IOException();
        return value;
    }

    private static long now() { return android.os.SystemClock.elapsedRealtime(); }
    private int remaining(long deadline) { return (int) Math.max(1, Math.min(5000, deadline - clock.getAsLong())); }

    private static JSONObject request(String address, String token, JSONObject body,
                                      String key, int timeoutMs) throws Exception {
        HttpsURLConnection connection = (HttpsURLConnection) new URL(address).openConnection();
        try {
            connection.setInstanceFollowRedirects(false);
            connection.setConnectTimeout(timeoutMs);
            connection.setReadTimeout(timeoutMs);
            connection.setRequestProperty("Authorization", "Bearer " + token);
            connection.setRequestProperty("Accept", "application/json");
            if (body != null) {
                connection.setRequestMethod("POST");
                connection.setDoOutput(true);
                connection.setRequestProperty("Content-Type", "application/json");
                if (!key.isEmpty()) connection.setRequestProperty("Idempotency-Key", key);
                byte[] encoded = body.toString().getBytes(StandardCharsets.UTF_8);
                connection.setFixedLengthStreamingMode(encoded.length);
                try (OutputStream stream = connection.getOutputStream()) { stream.write(encoded); }
            }
            int code = connection.getResponseCode();
            if (code < 200 || code >= 300) throw new HttpFailure(code);
            long deadline = now() + timeoutMs;
            try (InputStream in = connection.getInputStream(); ByteArrayOutputStream out = new ByteArrayOutputStream()) {
                byte[] buffer = new byte[2048];
                int count;
                while ((count = in.read(buffer)) != -1) {
                    if (out.size() + count > 65536 || now() > deadline) throw new IOException();
                    out.write(buffer, 0, count);
                }
                return new JSONObject(new String(out.toByteArray(), StandardCharsets.UTF_8));
            }
        } finally {
            connection.disconnect();
        }
    }

    private static final class HttpFailure extends IOException {
        final int code;
        HttpFailure(int code) { this.code = code; }
    }
}
