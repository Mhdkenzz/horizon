package dev.horizon.voice;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static dev.horizon.voice.ArcOrchestrator.CLAUSE_BREAK;
import static dev.horizon.voice.ArcOrchestrator.DISPLAY_ID;
import static dev.horizon.voice.ArcOrchestrator.WINDOW_ACTION;

final class DesktopPlacement {
    private static final String FULLSCREEN = "full[ -]?screen";
    private static final String MAXIMIZED = "maximi[sz]e(?:d)?";
    private static final String MODES = "(?:windowed|(?:un)?" + MAXIMIZED + "|" + FULLSCREEN + ")";
    private static final Pattern PLACEMENT_CLAUSE_BREAK = Pattern.compile(CLAUSE_BREAK.pattern()
            + "|\\s+and\\s+(?:then\\s+)?(?=(?:please\\s+)?put\\b)");
    private static final Pattern QUALIFIER = Pattern.compile("\\s+(?:(?:to|onto|on|in|into|at)\\s+"
            + "|(?:\\(|(?:without|not|no|out of)\\s+)?" + MODES + "\\b)");
    private static final Pattern EXIT_FULLSCREEN = Pattern.compile("^\\s+" + FULLSCREEN + "(?: mode)?(?: (?:for|in|on|from))?\\s+");
    private static final String JOIN = "(?:\\b(?:and|then)\\s+|,\\s*)";
    private static final Pattern EXTRA_CLAUSE = Pattern.compile(JOIN + "(?=\\S)"
            + "(?!(?:(?:without|not|no)\\s+)?" + MODES + "\\b|please[.!?]*$)");
    private static final Pattern JOINED_MODE_TARGET = Pattern.compile(JOIN
            + "(?:not\\s+)?(?:(?:un)?maximi[sz]e|" + FULLSCREEN + ")\\b"
            + "(?!(?:\\s+(?:it|them|this|that))?\\s*(?:[.!?]*$|" + JOIN + "))");
    private static final Pattern GENERIC_APP = Pattern.compile("it|them|this|that|these|those|laptop|desktop|computer|"
            + "(?:(?:a|an|any|my|this|that|the|all|both|active|current|focused|selected|open|frontmost|foreground|first|last|other|laptop|desktop) )*"
            + "(?:apps?|windows?|programs?|ones?|screens?|displays?|monitors?)");
    private static final String WORD = "[\\p{L}\\p{M}\\p{N}_]";

    private final String app, display, mode;

    DesktopPlacement(String app, String display, String mode) {
        this.app = app.toLowerCase(Locale.ROOT).replaceAll("\\s+", " ");
        this.display = display.toLowerCase(Locale.ROOT);
        this.mode = mode;
    }

    /** Invalid targets or missing app evidence throw; a reported layout that disagrees returns false. */
    static boolean matches(String request, List<DesktopPlacement> placements) throws IOException {
        String[] verifiedApps = new String[placements.size()];
        List<String> requestedApps = new ArrayList<>();
        List<List<Integer>> candidates = new ArrayList<>();
        String[] clauses = PLACEMENT_CLAUSE_BREAK.split(request.trim().toLowerCase(Locale.ROOT));
        if (clauses.length == 0) throw new IOException();
        for (String raw : clauses) {
            String clause = raw.trim().replaceAll("\\s+", " ");
            // A joined mode verb with its own target cannot verify the preceding app's mode.
            if (JOINED_MODE_TARGET.matcher(clause).find()) throw new IOException();
            Matcher action = WINDOW_ACTION.matcher(clause);
            int start = action.find() ? action.end() : 0;
            if (clause.substring(0, start).endsWith("exit")) {
                Matcher fullscreen = EXIT_FULLSCREEN.matcher(clause.substring(start));
                if (fullscreen.find()) start += fullscreen.end();
            }
            Matcher qualifier = QUALIFIER.matcher(clause);
            int end = qualifier.find(start) ? qualifier.start() : clause.length();
            Matcher id = DISPLAY_ID.matcher(clause);
            String display = id.find() ? id.group() : "";
            if (!display.isEmpty()) {
                end = Math.min(end, id.start());
                if (end < start || id.find()) throw new IOException();
            }
            String suffix = clause.substring(end);
            // Don't approve the first placement if another unresolved clause follows its destination.
            if (EXTRA_CLAUSE.matcher(suffix).find()) throw new IOException();
            String modes = clause.substring(0, start) + " " + suffix;
            boolean notFullscreen = modes.matches(".*\\b(?:without|not|no|exit|out of)\\s+" + FULLSCREEN + "\\b.*");
            boolean notMaximized = modes.matches(".*\\b(?:(?:without|not|no|out of)\\s+|un)" + MAXIMIZED + "\\b.*");
            boolean windowed = modes.matches(".*\\bwindowed\\b.*");
            boolean maximized = !notMaximized && modes.matches(".*\\b" + MAXIMIZED + "\\b.*");
            boolean fullscreen = !notFullscreen && modes.matches(".*\\b" + FULLSCREEN + "\\b.*");

            for (String target : clause.substring(start, end).split(",\\s*(?:and\\s+)?|\\s+and\\s+", -1)) {
                String name = target.trim().replaceFirst("[.!?]+$", "").replaceFirst("^(?:the|my) ", "");
                if (GENERIC_APP.matcher(name).matches()) throw new IOException();
                name = name.replaceFirst("(?:['’]s)? (?:apps?|windows?)$", "").replaceAll("^[\"“]|[\"”]$", "");
                if (name.isEmpty()) throw new IOException();
                boolean named = false;
                List<Integer> matching = new ArrayList<>();
                for (int i = 0; i < placements.size(); i++) {
                    DesktopPlacement p = placements.get(i);
                    if (!sameApp(name, p.app)) continue;
                    named = true;
                    if ((!display.isEmpty() && !display.equals(p.display)) || (windowed && !"windowed".equals(p.mode))
                            || (maximized && !"maximized".equals(p.mode)) || (fullscreen && !"fullscreen".equals(p.mode))
                            || (notMaximized && "maximized".equals(p.mode))
                            || (notFullscreen && "fullscreen".equals(p.mode))) continue;
                    if (name.equals(p.app)) verifiedApps[i] = name;
                    matching.add(i);
                }
                if (!named) throw new IOException();
                requestedApps.add(name);
                candidates.add(matching);
            }
        }

        int[] candidateUses = new int[placements.size()];
        for (int j = 0; j < requestedApps.size(); j++) {
            String name = requestedApps.get(j);
            List<Integer> matching = candidates.get(j);
            // Don't borrow an exact match for another app, even when it's on the wrong display.
            matching.removeIf(i -> !name.equals(placements.get(i).app) && requestedApps.contains(placements.get(i).app));
            for (int i : matching) candidateUses[i]++;
        }
        for (int j = 0; j < requestedApps.size(); j++) {
            String name = requestedApps.get(j);
            List<Integer> matching = candidates.get(j);
            if (matching.stream().anyMatch(i -> name.equals(verifiedApps[i]))) continue;
            // Keep a shared loose match available when this app has a less ambiguous candidate.
            int available = matching.stream().filter(i -> verifiedApps[i] == null)
                    .min(Comparator.comparingInt(i -> candidateUses[i])).orElse(-1);
            if (available < 0) return false;
            verifiedApps[available] = name;
        }
        // Any remaining windows still have to fit a requested app; there must be no extras.
        for (int j = 0; j < requestedApps.size(); j++) {
            for (int i : candidates.get(j)) if (verifiedApps[i] == null) verifiedApps[i] = requestedApps.get(j);
        }
        for (String verified : verifiedApps) if (verified == null) return false;
        return true;
    }

    private static boolean sameApp(String requested, String observed) {
        return wholeName(observed, requested);
    }

    private static boolean wholeName(String text, String name) {
        return Pattern.compile("(?<!" + WORD + ")" + Pattern.quote(name) + "(?!" + WORD + ")").matcher(text).find();
    }
}
