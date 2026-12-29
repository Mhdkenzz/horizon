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
    // Gates whether an answer needs source evidence, so it must not fire on incidental wording.
    // Gates whether a whole answer needs source evidence; unchanged from before immediate delivery, so ordinary chat
    // and advice are never newly gated. Wider wording only labels Boris lookups, which then get their own evidence
    // result through the unchecked-label path.
    private static final Pattern CURRENT = Pattern.compile("(?i)\\b(?:today|latest|current|weather|forecast|news|recent)\\b");
    // Whole everyday questions whose date wording is incidental to the question.
    private static final Pattern EVERYDAY_TODAY = Pattern.compile("(?i)^(?:(?:(?:hey|hi|ok|okay)\\s*,?\\s*)?(?:arc\\s*,?\\s*)?)?(?:what (?:should|could|can|shall) (?:i|we) (?:cook|eat|bake|make(?! of\\b)|drink)(?: for (?:breakfast|lunch|dinner|supper))? today(?: for (?:breakfast|lunch|dinner|supper))?"
            + "|what day is it today|what(?:['’]s| is) today['’]?s date|what(?:['’]s| is) the date today)$");
    // A Boris lookup is always a fact request, so wider time-sensitive wording, including any explicit as-of date,
    // is safe for labelling it and asking Boris for dated sources.
    // A clock query in the forms Slack's public lookup accepts ("look up time in Paris", "the time in Paris") or asks
    // ("what time is it in Tokyo"), but not a technical phrase such as "elapsed time in Python".
    private static final String CLOCK = "(?:^\\s*|\\blook up |\\bthe |\\bwhat(?:'s| is)? (?:the )?)time (?:is it )?in\\b"
            // "what time is sunset", "what time does it open", but not "what time complexity".
            + "|\\bwhat time (?:is|it is|does|do|did|will|are)\\b";
    private static final Pattern LIVE_LOOKUP = Pattern.compile(
            "(?i)\\b(?:now|right now|currently|at the moment|as of|tonight|tomorrow|yesterday|this (?:morning|afternoon|evening|week|weekend)|next (?:week|weekend))\\b|" + CLOCK);
    private static final Pattern SENSITIVE = Pattern.compile("(?i)\\b(?:sk-(?:or-v1-)?[a-z0-9_-]{12,}|xox[a-z]-[a-z0-9-]{10,}"
            + "|ghp_[a-z0-9]{36}|github_pat_[a-z0-9]{22}_[a-z0-9]{59}|xapp-\\d+-[a-z0-9]+-\\d+-[a-z0-9]+"
            + "|[a-z0-9._%+-]+@[a-z0-9.-]+\\.[a-z]{2,})\\b|\\bAIza[a-z0-9_-]{35}(?![a-z0-9_-])"
            + "|\\bglpat-[a-z0-9_-]{16,}(?![a-z0-9_-])");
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

    /** Whether current wording remains after removing complete everyday questions the phone can answer. */
    static boolean needsCurrentEvidence(String text) {
        StringBuilder rest = new StringBuilder();
        for (String sentence : text.split("[!?]|(?<!\\.)\\.(?!\\.)")) {
            if (!EVERYDAY_TODAY.matcher(sentence.trim()).matches()) rest.append(sentence).append(' ');
        }
        return isCurrentResearch(rest.toString());
    }

    // Wording that, anywhere in a prompt, asks for present facts; unlike "yesterday" or "as of", it is rarely incidental.
    private static final Pattern PRESENT_FACTS = Pattern.compile("(?i)\\b(?:right now|currently|at the moment)\\b"
            // "now" after another word ("the gold price now"); a leading "Now look up …" only says when to act.
            // and "as of" partway through a question ("gold price as of December 1"); an opening "As of Monday I
            // have …" only sets the scene.
            + "|(?<=\\S\\s)(?:now|as of)\\b|" + CLOCK);

    /** Whether a prompt asks for present facts, so a failed check withholds the synthesis built on them. */
    static boolean asksForPresentFacts(String prompt) {
        String facts = withoutLeadingTiming(prompt);
        return isCurrentResearch(facts) || PRESENT_FACTS.matcher(facts).find();
    }

    // A leading "Right now," or "Now" says when to act, not how recent the facts must be.
    private static String withoutLeadingTiming(String text) {
        return text.replaceFirst("(?i)^\\s*(?:right now|now)\\b[,:]?\\s*", "");
    }

    /** Whether a public lookup asks for time-sensitive facts, for labelling its answer and instructing Boris. */
    static boolean isTimeSensitiveLookup(String request) {
        String facts = withoutLeadingTiming(request);
        return isCurrentResearch(facts) || LIVE_LOOKUP.matcher(facts).find();
    }

    static boolean allCurrentClaimsSupported(String grades, int expected) {
        if (grades == null || expected <= 0 || !grades.matches("[0-2](?:[ \\t]*,[ \\t]*[0-2]){0,3}")) return false;
        String[] values = grades.split(",");
        if (values.length != expected) return false;
        for (String value : values) if (!"2".equals(value.trim())) return false;
        return true;
    }

    static boolean mayPublishCurrentAnswerWithEvidence(String prompt, List<ArcHarness.Result> results, String grades) {
        if (!isCurrentResearch(prompt) || sensitive(prompt) || ArcHarness.liveLaptopRequest(prompt)) return true;
        return citedClaimsSupported(grades, eligibleResearchAnswers(results));
    }

    // A web link Boris cites, in Markdown, Slack or bare form.
    private static final Pattern SOURCE_LINK = Pattern.compile("(?i)https?://[a-z0-9.-]+\\.[a-z]{2,}");
    // A calendar date: "December 8, 2026", "8 December 2026", "Dec 8" or 2026-12-08.
    private static final String MONTH = "(?:january|february|march|april|may|june|july|august|september|october"
            + "|november|december|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)\\.?";
    private static final Pattern DATED = Pattern.compile("(?i)\\b(?:\\d{4}-\\d{2}-\\d{2}\\b"
            + "|" + MONTH + " \\d{1,2}(?:st|nd|rd|th)?\\b|\\d{1,2}(?:st|nd|rd|th)? " + MONTH + " \\d{4}\\b)");

    /** Whether an answer cites a web source and a date, as Boris is told to for time-sensitive facts. */
    static boolean citesDatedSource(String answer) {
        return answer != null && SOURCE_LINK.matcher(answer).find() && DATED.matcher(answer).find();
    }

    /**
     * Whether every graded answer may be shown with only the "can't independently confirm" note. The grader can't
     * open links, so a relevant answer (1) that itself cites a dated web source counts the same as a 2; it is still
     * never called verified. 0, NA or a missing grade fails as before.
     */
    static boolean citedClaimsSupported(String grades, List<ArcHarness.Result> answers) {
        if (grades == null || answers.isEmpty() || !grades.matches("[0-2](?:[ \\t]*,[ \\t]*[0-2]){0,3}")) return false;
        String[] values = grades.split(",");
        if (values.length != answers.size()) return false;
        for (int i = 0; i < values.length; i++) {
            String value = values[i].trim();
            if ("2".equals(value)) continue;
            if (!"1".equals(value) || !citesDatedSource(answers.get(i).update.detail)) return false;
        }
        return true;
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

    /** Whether text holds an actual credential, token or email address; topic words such as "email" don't count. */
    static boolean sensitiveText(String text) { return SENSITIVE.matcher(text).find(); }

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
