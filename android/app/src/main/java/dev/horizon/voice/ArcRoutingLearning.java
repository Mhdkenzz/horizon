package dev.horizon.voice;

import java.util.ArrayList;
import java.util.Collections;
import java.util.EnumSet;
import java.util.List;
import java.util.Locale;
import java.util.regex.Pattern;

import static dev.horizon.voice.ArcHarness.Tool;
import static dev.horizon.voice.ArcOrchestrator.State;

/** Bounded quality estimates for Boris research; these scores do not select a route. */
final class ArcRoutingLearning {
    private static final int PER_TOPIC = 12;
    private static final long AGE = 30L * 86_400_000L;
    private static final Pattern TECHNICAL = Pattern.compile("(?i)\\b(?:docs|documentation|programming|software|api|python|java|linux|open source|llm|models?)\\b");
    private static final Pattern CURRENT = Pattern.compile("(?i)\\b(?:today|latest|current|weather|forecast|news|recent)\\b");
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
        for (String grade : grades) {
            add(new Sample(topic(prompt), Integer.parseInt(grade.trim()), now));
        }
        return raw;
    }

    static List<ArcHarness.Result> eligibleResearchAnswers(List<ArcHarness.Result> results) {
        List<ArcHarness.Result> answers = new ArrayList<>();
        EnumSet<Tool> seen = EnumSet.noneOf(Tool.class);
        for (ArcHarness.Result result : results) {
            if (result.call == null || result.tool != Tool.BORIS_LOOKUP || result.update.state != State.COMPLETED
                    || sensitive(result.call.input) || sensitive(result.update.detail) || result.update.detail.trim().isEmpty()) continue;
            if (seen.add(result.tool)) answers.add(result);
        }
        return answers;
    }

    static boolean isCurrentResearch(String text) { return CURRENT.matcher(text).find(); }

    static boolean allCurrentClaimsSupported(String grades, int expected) {
        if (grades == null || expected <= 0 || !grades.matches("[0-2](?:[ \\t]*,[ \\t]*[0-2]){0,3}")) return false;
        String[] values = grades.split(",");
        if (values.length != expected) return false;
        for (String value : values) if (!"2".equals(value.trim())) return false;
        return true;
    }

    static boolean mayPublishCurrentAnswerWithEvidence(String prompt, List<ArcHarness.Result> results, String grades) {
        if (!isCurrentResearch(prompt) || sensitive(prompt) || ArcHarness.liveLaptopRequest(prompt)) return true;
        return allCurrentClaimsSupported(grades, eligibleResearchAnswers(results).size());
    }

    String summary(long now) {
        StringBuilder text = new StringBuilder();
        for (Topic topic : Topic.values()) {
            int count = count(topic, now);
            if (count == 0) continue;
            if (text.length() > 0) text.append('\n');
            text.append("- ").append(topic.name().toLowerCase(Locale.ROOT)).append(": Boris ")
                    .append(count).append(" graded answers; quality estimates only, no alternate route.");
        }
        return text.length() == 0 ? "Arc has no recent Boris research grades yet." : "Estimated research quality:\n" + text;
    }

    private int count(Topic topic, long now) {
        int count = 0;
        for (Sample sample : history) {
            if (sample.topic == topic && sample.time <= now && now - sample.time < AGE) count++;
        }
        return count;
    }

    String snapshot() {
        StringBuilder saved = new StringBuilder();
        for (Sample sample : history) {
            if (saved.length() > 0) saved.append('\n');
            saved.append(sample.topic.name()).append('|').append(Tool.BORIS_LOOKUP.name()).append('|')
                    .append(sample.grade).append('|').append(sample.time);
        }
        return saved.toString();
    }

    static ArcRoutingLearning restore(String saved) {
        ArcRoutingLearning learning = new ArcRoutingLearning();
        if (saved.length() > 8192) return learning;
        for (String row : saved.split("\n")) {
            String[] parts = row.split("\\|", -1);
            if (parts.length != 4 || !Tool.BORIS_LOOKUP.name().equals(parts[1])) continue;
            try {
                int grade = Integer.parseInt(parts[2]);
                long time = Long.parseLong(parts[3]);
                if (grade >= 0 && grade <= 2 && time > 0) {
                    learning.add(new Sample(Topic.valueOf(parts[0]), grade, time));
                }
            } catch (IllegalArgumentException invalid) { /* Ignore corrupted rows. */ }
        }
        return learning;
    }

    private void add(Sample sample) {
        int count = 0;
        for (int i = history.size() - 1; i >= 0; i--) {
            Sample old = history.get(i);
            if (old.topic == sample.topic && ++count >= PER_TOPIC) history.remove(i);
        }
        history.add(sample);
    }

    private static boolean sensitive(String text) { return ArcHarness.privateRequest(text) || SENSITIVE.matcher(text).find(); }

    private static Topic topic(String text) {
        if (isCurrentResearch(text)) return Topic.CURRENT;
        if (TECHNICAL.matcher(text).find()) return Topic.TECHNICAL;
        return Topic.GENERAL;
    }

    private static final class Sample {
        final Topic topic;
        final int grade;
        final long time;
        Sample(Topic topic, int grade, long time) {
            this.topic = topic;
            this.grade = grade;
            this.time = time;
        }
    }
}
