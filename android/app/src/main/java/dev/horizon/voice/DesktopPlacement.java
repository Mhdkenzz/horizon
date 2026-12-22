package dev.horizon.voice;

import java.io.IOException;
import java.util.List;
import java.util.Locale;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static dev.horizon.voice.ArcOrchestrator.CLAUSE_BREAK;
import static dev.horizon.voice.ArcOrchestrator.DISPLAY_ID;
import static dev.horizon.voice.ArcOrchestrator.NAMED_WINDOW;
import static dev.horizon.voice.ArcOrchestrator.WINDOW_ACTION;

final class DesktopPlacement {
    private static final String FULLSCREEN = "full[ -]?screen";
    private static final String MODES = "(?:windowed|maximi[sz]e(?:d)?|" + FULLSCREEN + ")";
    private static final Pattern QUALIFIER = Pattern.compile("\\s+(?:(?:to|onto|on|in|into|at)\\s+"
            + "|(?:\\(|(?:without|not|no|out of)\\s+)?" + MODES + "\\b)");
    private static final Pattern EXIT_FULLSCREEN = Pattern.compile("^\\s+" + FULLSCREEN + "(?: mode)?(?: (?:for|in|on|from))?\\s+");
    private static final Pattern EXTRA_CLAUSE = Pattern.compile("(?:\\b(?:and|then)\\s+|,\\s*)(?=\\S)"
            + "(?!(?:(?:without|not|no)\\s+)?" + MODES + "\\b|please[.!?]*$)");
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
        boolean allRequested = true;
        String[] clauses = CLAUSE_BREAK.split(request.trim().toLowerCase(Locale.ROOT));
        if (clauses.length == 0) throw new IOException();
        for (String raw : clauses) {
            String clause = raw.trim().replaceAll("\\s+", " ");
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
            boolean windowed = modes.matches(".*\\bwindowed\\b.*");
            boolean maximized = modes.matches(".*\\bmaximi[sz]e(?:d)?\\b.*");
            boolean fullscreen = !notFullscreen && modes.matches(".*\\b" + FULLSCREEN + "\\b.*");

            for (String target : clause.substring(start, end).split(",\\s*(?:and\\s+)?|\\s+and\\s+", -1)) {
                String name = target.trim().replaceFirst("[.!?]+$", "").replaceFirst("^the ", "");
                if (GENERIC_APP.matcher(name).matches()) throw new IOException();
                name = name.replaceFirst("(?:['’]s)? (?:apps?|windows?)$", "").replaceAll("^[\"“]|[\"”]$", "");
                if (name.isEmpty()) throw new IOException();
                boolean named = false;
                boolean matched = false;
                for (int i = 0; i < placements.size(); i++) {
                    DesktopPlacement p = placements.get(i);
                    if (!sameApp(name, p.app)) continue;
                    named = true;
                    if ((!display.isEmpty() && !display.equals(p.display)) || (windowed && !"windowed".equals(p.mode))
                            || (maximized && !"maximized".equals(p.mode)) || (fullscreen && !"fullscreen".equals(p.mode))
                            || (notFullscreen && "fullscreen".equals(p.mode))) continue;
                    if (verifiedApps[i] != null && !sameApp(name, verifiedApps[i])) throw new IOException();
                    verifiedApps[i] = name;
                    matched = true;
                }
                if (!named) throw new IOException();
                allRequested &= matched;
            }
        }
        for (String verified : verifiedApps) if (verified == null) return false;
        return allRequested;
    }

    private static boolean sameApp(String requested, String observed) {
        Matcher known = NAMED_WINDOW.matcher(requested);
        return wholeName(observed, requested) || wholeName(requested, observed)
                || (known.find() && wholeName(observed, known.group()));
    }

    private static boolean wholeName(String text, String name) {
        return Pattern.compile("(?<!" + WORD + ")" + Pattern.quote(name) + "(?!" + WORD + ")").matcher(text).find();
    }
}
