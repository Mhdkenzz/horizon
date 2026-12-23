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
        check(DesktopPlacement.matches("Move my Calculator window to HDMI-1", List.of(calculator)), "A possessive is not part of the app name");
        invalid("Move my window to HDMI-1", calculator);
        String chromeWithChat = "Move the Chrome window with ChatGPT to HDMI-1";
        invalid(chromeWithChat, new DesktopPlacement("Chrome", "HDMI-1", "windowed"));
        invalid(chromeWithChat, new DesktopPlacement("ChatGPT Desktop", "HDMI-1", "windowed"));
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
        invalid("Move Cloudroom to HDMI-1 and maximize ChatGPT", cloud);
        invalid("Move Cloudroom to HDMI-1 and maximize this ChatGPT window", cloud);
        invalid("Move Cloudroom to HDMI-1 and unmaximize ChatGPT", new DesktopPlacement("Cloudroom", "HDMI-1", "windowed"));
        invalid("Move Cloudroom to HDMI-1 and fullscreen ChatGPT", new DesktopPlacement("Cloudroom", "HDMI-1", "fullscreen"));
        check(!DesktopPlacement.matches("Put Cloudroom on HDMI-1 without fullscreen", List.of(new DesktopPlacement("Cloudroom", "HDMI-1", "fullscreen"))),
                "Keep verifying explicit requests to avoid fullscreen");
        overlappingNamesNeedDistinctPlacements();
        joinedPlacementsAndModes();
        System.out.println("Desktop placement tests passed");
    }

    private static void overlappingNamesNeedDistinctPlacements() throws IOException {
        String request = "Move Firefox and Firefox Developer Edition to HDMI-1";
        DesktopPlacement firefox = new DesktopPlacement("Firefox", "HDMI-1", "windowed");
        DesktopPlacement developer = new DesktopPlacement("Firefox Developer Edition", "HDMI-1", "windowed");
        invalid(request, firefox);
        check(DesktopPlacement.matches(request, List.of(developer, firefox))
                        && DesktopPlacement.matches("Move Firefox Developer Edition and Firefox to HDMI-1", List.of(firefox, developer)),
                "Use both exact matches regardless of request and reply order");
        check(DesktopPlacement.matches(request, List.of(new DesktopPlacement("Mozilla Firefox Developer Edition", "HDMI-1", "windowed"),
                        new DesktopPlacement("Mozilla Firefox", "HDMI-1", "windowed"))),
                "Don't take a shared loose match when the first app has its own placement");
        DesktopPlacement developerOnOtherDisplay = new DesktopPlacement("Firefox Developer Edition", "HDMI-2", "windowed");
        check(!DesktopPlacement.matches("Move Firefox to HDMI-2; move Firefox Developer Edition to HDMI-1",
                List.of(firefox, developerOnOtherDisplay)), "Do not use fuzzy matches to swap two exact app names");
    }

    private static void joinedPlacementsAndModes() throws IOException {
        String request = "Move Firefox to HDMI-1 and put Calculator on the laptop screen";
        DesktopPlacement firefox = new DesktopPlacement("Firefox", "HDMI-1", "windowed");
        DesktopPlacement calculator = new DesktopPlacement("Calculator", "eDP-1", "windowed");
        check(DesktopPlacement.matches(request, List.of(calculator, firefox)), "A joined put clause verifies both apps");
        invalid(request, firefox);
        invalid(request, calculator);

        DesktopPlacement maximized = new DesktopPlacement("Chrome", "HDMI-1", "maximized");
        DesktopPlacement windowed = new DesktopPlacement("Chrome", "HDMI-1", "windowed");
        DesktopPlacement fullscreen = new DesktopPlacement("Chrome", "HDMI-1", "fullscreen");
        for (String notMaximized : List.of("Move Chrome to HDMI-1 not maximized", "Unmaximize Chrome on HDMI-1",
                "Move Chrome to HDMI-1 and unmaximize it")) {
            check(!DesktopPlacement.matches(notMaximized, List.of(maximized))
                            && DesktopPlacement.matches(notMaximized, List.of(windowed))
                            && DesktopPlacement.matches(notMaximized, List.of(fullscreen)),
                    "A negated maximized mode requires any other mode");
        }
        check(DesktopPlacement.matches("Move Chrome to HDMI-1 and maximize it", List.of(maximized))
                        && !DesktopPlacement.matches("Move Chrome to HDMI-1 and maximize it", List.of(windowed)),
                "A joined mode-only action still applies to the preceding app");
        check(DesktopPlacement.matches("Move Chrome to HDMI-1 and maximize", List.of(maximized))
                        && DesktopPlacement.matches("Move Chrome to HDMI-1 and fullscreen this", List.of(fullscreen)),
                "Joined mode verbs without a separate target still apply to the preceding app");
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
