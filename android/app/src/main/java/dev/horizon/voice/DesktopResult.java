package dev.horizon.voice;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.IOException;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;

import static dev.horizon.voice.ArcOrchestrator.DISPLAY_ID;
import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.NAMED_WINDOW;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** Checks the desktop observations returned by Hermes. Does not make network requests. */
final class DesktopResult {
    private DesktopResult() { }

    static Update observed(String remoteId, String output, String request) {
        try {
            JSONObject result = new JSONObject(output);
            String status = result.optString("status");
            if ("clarification".equals(status)) {
                return Update.clarification(remoteId,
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
                            return new Update(State.FAILED, remoteId, "Hermes didn't verify every requested window. Observed:\n" + report);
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
                return new Update(mismatch ? State.FAILED : State.COMPLETED, remoteId,
                        (mismatch ? "Reported layout doesn't match the request:\n" : "Reported after rechecking:\n") + report);
            }
        } catch (Exception unverified) {
            // Unstructured text or a bare success claim is not placement evidence.
        }
        return Update.problem(State.FAILED, remoteId, "Hermes didn't return a verifiable final window layout. Check the laptop before retrying.", Cause.INVALID_RESULT);
    }

    static Update observedDesktop(String remoteId, String output, ArcOrchestrator.Job job) {
        try {
            JSONObject result = new JSONObject(output);
            String status = result.optString("status");
            if ("clarification".equals(status)) {
                return Update.clarification(remoteId, "Hermes couldn't identify the target. Please give the exact installed app name.");
            }
            if (job.capability == ArcOrchestrator.Capability.DESKTOP_APP && "app_visible".equals(status)) {
                String app = label(result, "app");
                if (app.equalsIgnoreCase(ArcDelegationSkills.appName(job.request))) {
                    return new Update(State.COMPLETED, remoteId, "Hermes rechecked: " + app + " is open on the laptop.");
                }
            }
            if (job.capability == ArcOrchestrator.Capability.DESKTOP_STATUS && "apps_observed".equals(status)) {
                if (ArcDelegationSkills.statusApp(job.request) != null) throw new IOException();
                JSONArray apps = result.getJSONArray("apps");
                if (apps.length() > 30) throw new IOException();
                StringBuilder list = new StringBuilder();
                for (int i = 0; i < apps.length(); i++) {
                    if (i > 0) list.append(", ");
                    list.append(label(new JSONObject().put("app", apps.get(i)), "app"));
                }
                return new Update(State.COMPLETED, remoteId, apps.length() == 0
                        ? "Hermes checked: no open app windows." : "Open on the laptop: " + list + ".");
            }
            if (job.capability == ArcOrchestrator.Capability.DESKTOP_STATUS && "app_checked".equals(status)) {
                String app = ArcDelegationSkills.statusApp(job.request);
                Object open = result.opt("open");
                if (app != null && app.equalsIgnoreCase(label(result, "app")) && open instanceof Boolean) {
                    return new Update(State.COMPLETED, remoteId, app + ((Boolean) open ? " is open." : " is not open."));
                }
            }
        } catch (Exception unverified) {
            // A bare claim is not verification.
        }
        return Update.problem(State.FAILED, remoteId, "Hermes didn't verify the requested desktop result. Check the laptop before retrying.", Cause.INVALID_RESULT);
    }

    static Update laptop(String remoteId, String output, ArcOrchestrator.Capability capability) {
        try {
            JSONObject result = new JSONObject(output);
            if (capability == ArcOrchestrator.Capability.LAPTOP_SPECS && "laptop_specs".equals(result.optString("status"))) {
                double ram = number(result, "ram_gib", 0.25, 4096);
                return new Update(State.COMPLETED, remoteId, "CPU: " + label(result, "cpu") + "; RAM: " + ram
                        + " GiB; GPU: " + label(result, "gpu") + ".");
            }
            if (capability == ArcOrchestrator.Capability.LAPTOP_HEALTH && "laptop_health".equals(result.optString("status"))
                    && Boolean.TRUE.equals(result.opt("reachable"))) {
                return new Update(State.COMPLETED, remoteId, "Hermes reached the laptop now. " + (result.has("cpu_c")
                        ? "Reported CPU temperature: " + number(result, "cpu_c", -20, 150) + " °C."
                        : "No reliable CPU temperature reading was available."));
            }
        } catch (Exception invalid) { /* Don't guess from a malformed observation. */ }
        return Update.problem(State.FAILED, remoteId, "Hermes did not return a verified laptop observation.", Cause.INVALID_RESULT);
    }

    private static double number(JSONObject obj, String key, double min, double max) throws IOException {
        Object value = obj.opt(key);
        if (!(value instanceof Number)) throw new IOException();
        double result = ((Number) value).doubleValue();
        if (!Double.isFinite(result) || result < min || result > max) throw new IOException();
        return result;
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
}
