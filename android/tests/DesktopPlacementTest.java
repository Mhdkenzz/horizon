package dev.horizon.voice;

import java.io.IOException;
import java.util.List;

public final class DesktopPlacementTest {
    public static void main(String[] args) throws IOException {
        String request = "Move Calculator to HDMI-1";
        DesktopPlacement calculator = new DesktopPlacement("Calculator", "HDMI-1", "windowed");
        DesktopPlacement clock = new DesktopPlacement("Clock", "HDMI-2", "windowed");
        invalid(request, clock);
        check(DesktopPlacement.matches(request, List.of(calculator)), "Calculator on the requested display is verified");
        check(!DesktopPlacement.matches(request, List.of(new DesktopPlacement("Calculator", "HDMI-2", "windowed"))),
                "The correct app on the wrong display is not verified");
        check(!DesktopPlacement.matches(request + " in fullscreen mode", List.of(calculator)),
                "The actual mode must match an explicit mode in the request");
        check(!DesktopPlacement.matches(request + " in full screen", List.of(calculator)),
                "Spaced mode names still constrain the result");
        check(!DesktopPlacement.matches(request, List.of(calculator, clock)), "Do not accept an extra, unrequested app");
        check(!DesktopPlacement.matches(request, List.of(calculator, new DesktopPlacement("Calculator", "HDMI-2", "windowed"))),
                "An extra placement for the right app must still follow the request");

        check(DesktopPlacement.matches("Move the chrome window to HDMI-1", List.of(new DesktopPlacement("Google Chrome", "hdmi-1", "maximized"))),
                "A whole-word short name can match a reported app name");
        invalid("Move chrome to HDMI-1", new DesktopPlacement("Chromebook Utility", "HDMI-1", "windowed"));
        invalid("Move the active window to HDMI-1", new DesktopPlacement("Active Window", "HDMI-1", "windowed"));
        invalid("Move the active window HDMI-1", new DesktopPlacement("HDMI-1", "HDMI-1", "windowed"));
        invalid("Move the window to HDMI-1 near Calculator", calculator);

        String two = request + "; put Clock on HDMI-2";
        invalid(two, calculator);
        check(DesktopPlacement.matches(two, List.of(clock, calculator)), "Each clause is matched independently of reply order");
        check(DesktopPlacement.matches(request + " and move Clock to HDMI-2", List.of(clock, calculator)),
                "Use the planner's clause boundaries for joined requests");
        invalid(request + " and put Clock on the laptop screen", calculator);
        invalid(request + ", Clock to the laptop screen", calculator);
        check(!DesktopPlacement.matches(request + "; move Calculator to HDMI-2", List.of(calculator)),
                "Matching an app in one clause cannot satisfy a different display in another clause");

        DesktopPlacement chat = new DesktopPlacement("ChatGPT Desktop", "eDP-1", "windowed");
        DesktopPlacement cloud = new DesktopPlacement("Cloudroom", "HDMI-1", "maximized");
        check(DesktopPlacement.matches("Move ChatGPT to the laptop screen", List.of(chat)),
                "Keep accepting descriptive displays with no explicit display ID");
        check(DesktopPlacement.matches("Maximize Cloudroom on HDMI-1; put ChatGPT on eDP-1 without fullscreen", List.of(chat, cloud)),
                "Keep verifying Cloudroom and ChatGPT display and mode requests");
        invalid("Move Cloudroom and ChatGPT to HDMI-1", cloud);
        check(!DesktopPlacement.matches("Put Cloudroom on HDMI-1 without fullscreen", List.of(new DesktopPlacement("Cloudroom", "HDMI-1", "fullscreen"))),
                "Keep verifying explicit requests to avoid fullscreen");
        System.out.println("Desktop placement tests passed");
    }

    private static void invalid(String request, DesktopPlacement... placements) {
        try {
            DesktopPlacement.matches(request, List.of(placements));
            throw new AssertionError("Expected invalid window evidence for: " + request);
        } catch (IOException expected) { }
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
