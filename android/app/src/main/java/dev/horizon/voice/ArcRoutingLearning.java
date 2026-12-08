package dev.horizon.voice;

import java.util.ArrayList;
import java.util.Collections;
import java.util.EnumSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.regex.Pattern;

import static dev.horizon.voice.ArcHarness.Tool;
import static dev.horizon.voice.ArcOrchestrator.State;

/** Bounded estimates of public answer quality, separate from permission checks and delivery status. */
final class ArcRoutingLearning {
    private static final int PER_ROUTE = 12;
    private static final long AGE = 30L * 86_400_000L;
    private static final long RECHECK = 7L * 86_400_000L;
    private static final Pattern TECHNICAL = Pattern.compile("(?i)\\b(?:docs|documentation|programming|software|api|python|java|linux|open source|llm|models?)\\b");
    private static final Pattern CURRENT = Pattern.compile("(?i)\\b(?:today|latest|current|weather|forecast|news|recent)\\b");
    private static final Pattern EXPLICIT = Pattern.compile("(?i)\\b(?:boris|hermes|arc web)\\b");
    private static final Pattern SENSITIVE = Pattern.compile("(?i)\\b(?:sk-(?:or-v1-)?[a-z0-9_-]{12,}|xox[a-z]-[a-z0-9-]{10,}|[a-z0-9._%+-]+@[a-z0-9.-]+\\.[a-z]{2,})\\b");
    private enum Topic { TECHNICAL, CURRENT, GENERAL }

    interface Judge { String grade(List<ArcHarness.Result> answers) throws Exception; }

    private final List<Sample> history = new ArrayList<>();

    String learn(String prompt, List<ArcHarness.Result> results, Judge judge, long now) {
        if (sensitive(prompt) || ArcHarness.liveLaptopRequest(prompt)) return null;
        List<ArcHarness.Result> answers = eligibleResearchAnswers(results);
        if (answers.isEmpty()) return null;
        String raw;
        try { raw = judge.grade(Collections.unmodifiableList(answers)).trim(); }
        catch (Exception unavailable) { return null; }
        if (!raw.matches("[0-2](?:[ \\t]*,[ \\t]*[0-2])?")) return raw;
        String[] grades = raw.split(",");
        if (grades.length != answers.size()) return raw;
        for (int i = 0; i < grades.length; i++) {
            ArcHarness.Result answer = answers.get(i);
            add(new Sample(topic(answer.call.input), answer.tool, Integer.parseInt(grades[i].trim()), now));
        }
        return raw;
    }

    static List<ArcHarness.Result> eligibleResearchAnswers(List<ArcHarness.Result> results) {
        List<ArcHarness.Result> answers = new ArrayList<>();
        Set<Tool> seen = EnumSet.noneOf(Tool.class);
        for (ArcHarness.Result result : results) {
            if (result.call == null || !research(result.tool) || result.update.state != State.COMPLETED
                    || sensitive(result.call.input) || sensitive(result.update.detail) || result.update.detail.trim().isEmpty()) continue;
            if (seen.add(result.tool)) answers.add(result);
        }
        return answers;
    }

    static boolean isCurrentResearch(String text) { return CURRENT.matcher(text).find(); }

    static boolean allCurrentClaimsVerified(String grades, int expected) {
        if (grades == null || expected <= 0 || !grades.matches("[0-2](?:[ \\t]*,[ \\t]*[0-2]){0,3}")) return false;
        String[] values = grades.split(",");
        if (values.length != expected) return false;
        for (String value : values) if (!"2".equals(value.trim())) return false;
        return true;
    }

    static boolean mayPublishCurrentAnswer(String prompt, List<ArcHarness.Result> results, String grades) {
        if (!isCurrentResearch(prompt) || sensitive(prompt) || ArcHarness.liveLaptopRequest(prompt)) return true;
        return allCurrentClaimsVerified(grades, eligibleResearchAnswers(results).size());
    }

    String hint(String prompt, Set<Tool> tools, long now) {
        if (sensitive(prompt) || ArcHarness.liveLaptopRequest(prompt) || EXPLICIT.matcher(prompt).find()
                || !tools.contains(Tool.ARC_WEB) || !tools.contains(Tool.BORIS_LOOKUP)) return "";
        Stats scores = stats(topic(prompt), now);
        Tool preferred = scores.preferred();
        if (preferred != null) {
            Tool other = preferred == Tool.ARC_WEB ? Tool.BORIS_LOOKUP : Tool.ARC_WEB;
            if (now - scores.latest(other) >= RECHECK && now - scores.latest(preferred) < RECHECK) return explore(other);
            return "On similar public research, prefer " + preferred.id + " if either research tool fits. "
                    + "This is a tentative quality estimate, not authorization or a reason to ignore the user.\n";
        }
        if (Math.max(scores.webCount, scores.borisCount) > 0 && Math.min(scores.webCount, scores.borisCount) < 3
                && scores.webCount != scores.borisCount) {
            return explore(scores.webCount < scores.borisCount ? Tool.ARC_WEB : Tool.BORIS_LOOKUP);
        }
        return "";
    }

    private static String explore(Tool tool) {
        return "If public research is already needed and both tools are equally appropriate, consider " + tool.id
                + " for this lookup; it has less recent quality evidence. Do not make an extra call just to learn.\n";
    }

    String summary(long now) {
        StringBuilder text = new StringBuilder();
        for (Topic topic : Topic.values()) {
            Stats scores = stats(topic, now);
            if (scores.webCount + scores.borisCount == 0) continue;
            Tool preferred = scores.preferred();
            if (text.length() > 0) text.append('\n');
            text.append("- ").append(topic.name().toLowerCase(Locale.ROOT)).append(": Arc web ").append(scores.webCount)
                    .append(", Boris ").append(scores.borisCount).append(" graded answers. ")
                    .append(preferred == null ? "No clear preference." : "Tentatively prefer " + (preferred == Tool.ARC_WEB ? "Arc web." : "Boris."));
        }
        return text.length() == 0 ? "Arc has no recent research grades yet." : "Estimated research quality:\n" + text;
    }

    private Stats stats(Topic topic, long now) {
        Stats scores = new Stats();
        for (Sample sample : history) {
            if (sample.topic != topic || sample.time > now || now - sample.time >= AGE) continue;
            if (sample.tool == Tool.ARC_WEB) {
                scores.web += sample.grade;
                scores.webCount++;
                scores.latestWeb = Math.max(scores.latestWeb, sample.time);
            } else {
                scores.boris += sample.grade;
                scores.borisCount++;
                scores.latestBoris = Math.max(scores.latestBoris, sample.time);
            }
        }
        return scores;
    }

    String snapshot() {
        StringBuilder saved = new StringBuilder();
        for (Sample sample : history) {
            if (saved.length() > 0) saved.append('\n');
            saved.append(sample.topic.name()).append('|').append(sample.tool.name()).append('|')
                    .append(sample.grade).append('|').append(sample.time);
        }
        return saved.toString();
    }

    static ArcRoutingLearning restore(String saved) {
        ArcRoutingLearning learning = new ArcRoutingLearning();
        if (saved.length() > 8192) return learning;
        for (String row : saved.split("\n")) {
            String[] parts = row.split("\\|", -1);
            if (parts.length != 4) continue;
            try {
                Tool tool = Tool.valueOf(parts[1]);
                int grade = Integer.parseInt(parts[2]);
                long time = Long.parseLong(parts[3]);
                if (research(tool) && grade >= 0 && grade <= 2 && time > 0) {
                    learning.add(new Sample(Topic.valueOf(parts[0]), tool, grade, time));
                }
            } catch (IllegalArgumentException invalid) { /* Ignore corrupted rows. */ }
        }
        return learning;
    }

    private void add(Sample sample) {
        int count = 0;
        for (int i = history.size() - 1; i >= 0; i--) {
            Sample old = history.get(i);
            if (old.topic == sample.topic && old.tool == sample.tool && ++count >= PER_ROUTE) history.remove(i);
        }
        history.add(sample);
    }

    private static boolean research(Tool tool) { return tool == Tool.ARC_WEB || tool == Tool.BORIS_LOOKUP; }
    private static boolean sensitive(String text) { return ArcHarness.privateRequest(text) || SENSITIVE.matcher(text).find(); }

    private static Topic topic(String text) {
        if (isCurrentResearch(text)) return Topic.CURRENT;
        if (TECHNICAL.matcher(text).find()) return Topic.TECHNICAL;
        return Topic.GENERAL;
    }

    private static final class Stats {
        int web, boris, webCount, borisCount;
        long latestWeb, latestBoris;

        long latest(Tool tool) { return tool == Tool.ARC_WEB ? latestWeb : latestBoris; }

        Tool preferred() {
            if (webCount < 3 || borisCount < 3) return null;
            double difference = (double) web / webCount - (double) boris / borisCount;
            if (Math.abs(difference) < 0.5) return null;
            return difference > 0 ? Tool.ARC_WEB : Tool.BORIS_LOOKUP;
        }
    }

    private static final class Sample {
        final Topic topic;
        final Tool tool;
        final int grade;
        final long time;
        Sample(Topic topic, Tool tool, int grade, long time) {
            this.topic = topic;
            this.tool = tool;
            this.grade = grade;
            this.time = time;
        }
    }
}
