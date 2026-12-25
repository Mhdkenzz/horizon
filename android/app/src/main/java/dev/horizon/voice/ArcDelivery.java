package dev.horizon.voice;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static dev.horizon.voice.ArcOrchestrator.Capability;
import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

/**
 * Decides what reaches the conversation and when. An agent's completed result is shown as soon as Arc reads it,
 * so a slow or failed planner or grader can never hide it. A current claim from Boris is labelled unchecked in
 * that same message, so it never sits in the transcript, or later model context, looking verified. The final
 * reply then adds only what is new.
 */
final class ArcDelivery {
    /** How much of each Boris reply the research grader receives. */
    static final int GRADED_EXCERPT = 2400;
    /** How much of a reply Android TTS reads before pointing to the transcript. */
    static final int SPEECH_LIMIT = 1200;
    static final String UNCHECKED_HEAD = "Boris says (not checked yet):";
    static final String UNCHECKED_LABEL = UNCHECKED_HEAD + " ";
    static final String UNMATCHED_LAYOUT_HEAD =
            "This is what Hermes sees, but it doesn't match what you asked for. Check the laptop:\n";
    static final String UNSUPPORTED_CURRENT =
            "Boris didn't find a solid enough source for that, so I'd rather not guess.";
    /** Nobody was asked, or the web couldn't be read. */
    static final String NOT_LOOKED_UP = "I couldn't look that up just now, so I'd rather not guess.";
    static final String UNVERIFIED_NOTE =
            "Heads up, Boris's sources don't really back up that answer, so don't count on it yet.";
    static final String SHOWN_RECALL = "(Arc showed the agents' results on the device.)";
    static final String SENSITIVE_RECALL = "(Arc showed Boris's result on the device. It held sensitive text, so it isn't kept in model history.)";
    private static final String MORE = " The rest is in our chat.";
    private static final String OMITTED = "There's more in our chat.";
    private static final Pattern SUBJECT = Pattern.compile("\\((?:[^()\\n]|\\([^()\\n]*\\))*\\)[ \\n]");
    private static final Pattern CONTINUATION = Pattern.compile("[ \t]|[-*+>|]|\\d+[.)]");
    private static final Pattern FENCE = Pattern.compile("^\\s*(`{3,}|~{3,})(.*)$");
    // Arc's grader can't open sources, so it can never confirm that a time-sensitive answer is current; this note is
    // the most Arc ever says in favour of one.
    static final String NOT_CHECKED_NOTE =
            "Heads up, I haven't double-checked what Boris found.";
    // The same note once the user has pressed Stop, so the reply opens with that.
    static final String STOPPED_UNCHECKED_NOTE =
            "Okay, I stopped, so I haven't double-checked what Boris found.";
    // Wording saved by earlier versions, which stored results and notes still start with.
    private static final String OLD_UNCHECKED_HEAD = "Boris replied (not yet source-checked):";
    private static final String[] NOTES = {UNVERIFIED_NOTE, NOT_CHECKED_NOTE, STOPPED_UNCHECKED_NOTE,
            "Note: I couldn't confirm Boris's answer from the sources it cited, so treat this current claim as unverified.",
            "Note: Arc can't independently confirm Boris's answer, so treat time-sensitive claims from it as unverified."};
    // Heads Arc itself puts before an agent result. Clipping keeps them, so a stored result never loses its source
    // or verification status. Longest first, so the unchecked head is never mistaken for the plain Boris head.
    private static final String[] HEADS = {OLD_UNCHECKED_HEAD, UNCHECKED_HEAD, "Boris replied:", "Hermes replied:",
            "Boris says:", "Hermes says:"};
    // Only these exact attribution lines, such as "Here's what Boris found:", go with a repeated result; any other
    // lead-in, including a caveat that names an agent, is kept.
    // Each names the agent it introduces, so "Hermes replied:" never goes with a repeat of Boris's text.
    private static final Pattern BORIS_LEAD_IN = leadIn("boris"), HERMES_LEAD_IN = leadIn("hermes");

    private static Pattern leadIn(String agent) {
        return Pattern.compile("(?i)(?:here(?:'s| is) what " + agent + " (?:found|said|reported|replied)|"
                + agent + " (?:found|said|says|reported|replied))[ \t]*:[ \t]*\n");
    }

    /** A result already saved to this turn, kept with its job so later text can be matched to it. */
    static final class Shown {
        final ArcOrchestrator.Job job;
        final Update update;
        final String message;

        Shown(ArcOrchestrator.Job job, Update update, String message) {
            this.job = job;
            this.update = update;
            this.message = message;
        }

        boolean fromBoris() { return !job.capability.desktop(); }
    }

    /** What Arc saves and what it reads aloud. A null {@code saved} means there is nothing new to save. */
    static final class Reply {
        final String saved;
        final String spoken;

        Reply(String saved, String spoken) {
            this.saved = saved;
            this.spoken = spoken;
        }
    }

    private ArcDelivery() { }

    /**
     * The result to show immediately for a finished job, or null if this update has nothing to show yet.
     * {@code currentClaim} marks a turn asking for time-sensitive information.
     */
    static Shown immediate(ArcOrchestrator.Job job, Update update, boolean currentClaim) {
        return immediate(job, update, currentClaim, true);
    }

    /** @param named whether a Boris result says which lookup it answers, needed once a turn has several */
    static Shown immediate(ArcOrchestrator.Job job, Update update, boolean currentClaim, boolean named) {
        if (job == null || update == null || update.detail == null) return null;
        // Show the observed layout even if the planner leaves it out of its answer.
        if (job.capability == Capability.WINDOWS && update.state == State.FAILED && update.cause == Cause.INVALID_RESULT
                && update.detail.startsWith(UNMATCHED_LAYOUT_HEAD)) return new Shown(job, update, update.detail);
        if (update.state != State.COMPLETED || update.detail.trim().isEmpty()) return null;
        boolean boris = job.capability == Capability.CLOUD_LOOKUP;
        boolean unchecked = boris && (currentClaim || ArcRoutingLearning.isTimeSensitiveLookup(job.request));
        String head = unchecked ? UNCHECKED_HEAD : job.capability.desktop() ? "Hermes says:" : "Boris says:";
        String detail = update.detail.trim();
        // A multi-line reply, or one that opens with Markdown block syntax, starts on its own line, so the formatter
        // still sees its first line (a table header, fence or heading) intact.
        String separator = detail.contains("\n") || detail.matches("(?s)(?:```|~~~|#|>|[-*+] |\\d+[.)] |\\|).*") ? "\n" : " ";
        // A Boris result names the approved lookup it answers, so several results in one turn can be told apart.
        String subject = boris && named ? job.request.replaceFirst("(?i)^\\s*look up\\s+", "").trim() : "";
        String about = subject.isEmpty() ? "" : "(" + subject + ")" + separator;
        return new Shown(job, update, head + (about.isEmpty() ? separator : " " + about) + detail);
    }

    /** Whether any shown result carries the not-yet-source-checked label. */
    /**
     * Whether the grader scored an unchecked result whose lookup is time-sensitive: its own request says so, or the
     * turn does, since the planner may have shortened the time wording away. Time-sensitive lookups are graded first,
     * so a background lookup is scored only when no marked one finished. Identity ties a grade to its lookup.
     */
    static boolean scoresUnchecked(List<Shown> shown, List<ArcHarness.Result> graded, boolean turnFresh) {
        for (Shown result : shown) {
            if (!result.message.startsWith(UNCHECKED_HEAD)) continue;
            if (!turnFresh && !ArcRoutingLearning.isTimeSensitiveLookup(result.job.request)) continue;
            for (ArcHarness.Result answer : graded) if (answer.update == result.update) return true;
        }
        return false;
    }

    /** Whether a shown Boris result came from a lookup whose own request is time-sensitive. */
    static boolean timeSensitiveLookupShown(List<Shown> shown) {
        for (Shown result : shown) {
            if (result.fromBoris() && ArcRoutingLearning.isTimeSensitiveLookup(result.job.request)) return true;
        }
        return false;
    }

    static boolean hasUnchecked(List<Shown> shown) {
        for (Shown result : shown) if (result.message.startsWith(UNCHECKED_HEAD)) return true;
        return false;
    }

    static boolean borisShown(List<Shown> shown) { return borisCount(shown) > 0; }

    private static int borisCount(List<Shown> shown) {
        int count = 0;
        for (Shown result : shown) if (result.fromBoris()) count++;
        return count;
    }

    /**
     * The reply after a current claim's evidence check, given the planner's answer. {@code supported} is the
     * publication decision. A shown time-sensitive answer is never described as verified: at best Arc says it can't
     * confirm it is current.
     */
    static String afterEvidenceCheck(String answer, boolean supported, List<Shown> shown) {
        int boris = borisCount(shown);
        String text = answer == null ? "" : answer.trim();
        // Without a shown Boris answer there is nothing to qualify, so an unsupported current claim is withheld.
        if (!supported && boris == 0) return UNSUPPORTED_CURRENT;
        // Notes come before the synthesis, so speech truncation can only cut the synthesis, never the warning, and the
        // rest of the answer, such as advice unrelated to Boris's claim, is kept.
        String note = !supported ? UNVERIFIED_NOTE : hasUnchecked(shown) ? NOT_CHECKED_NOTE : null;
        if (note == null) return answer;
        if (note.equals(NOT_CHECKED_NOTE) && (text + "\n\n").startsWith(ArcHarness.STOPPED + "\n\n")) {
            note = STOPPED_UNCHECKED_NOTE;
            text = text.substring(ArcHarness.STOPPED.length()).trim();
        }
        return text.isEmpty() ? note : note + "\n\n" + text;
    }

    /**
     * Clips stored text to its last {@code maxChars} characters, as recall does, but keeps a leading result head so a
     * clipped agent result still says who produced it and whether it was checked. A labelled result too long to keep
     * with its head is omitted, returning "", rather than shown as an unlabelled fragment.
     */
    static String clipKeepingLabel(String text, int maxChars, String marker) {
        if (text == null) return "";
        if (text.length() <= maxChars) return text;
        String prefix = headOf(text);
        if (prefix == null) prefix = preambleOf(text);
        if (prefix != null) {
            int body = maxChars - prefix.length() - marker.length();
            return body > 0 ? prefix + marker + text.substring(text.length() - body) : "";
        }
        return marker + text.substring(text.length() - Math.max(0, maxChars - marker.length()));
    }

    /**
     * Whether the finished reply can take the place of the results shown while it was being written. It must answer in
     * its own right and carry over what each result said, every result must have been a success, and a Boris result's
     * source link must have survived.
     */
    static boolean standsAlone(String reply, List<Shown> shown) {
        if (shown.isEmpty() || reply == null) return false;
        String text = reply.trim();
        String note = leadingNote(text);
        if (note != null) text = text.substring(note.length()).trim();
        // "As shown above" would point at nothing.
        if (text.isEmpty() || text.matches("(?is).*\\b(?:above|already (?:shown|seen))\\b.*")) return false;
        for (Shown result : shown) {
            if (result.update.state != State.COMPLETED || !carriesOver(text, result.update.detail)) return false;
            if (!result.fromBoris()) continue;
            boolean cited = false, kept = false;
            Matcher links = LINK.matcher(result.update.detail);
            while (links.find()) {
                cited = true;
                kept |= text.contains(links.group().replaceFirst("[/.,;:!?]+$", ""));
            }
            if (cited && !kept) return false;
        }
        return true;
    }

    /**
     * Adds the source Boris gave when the reply retells his answer without it, so the reply can replace the raw result
     * instead of saying it a second time.
     */
    static String withSources(String reply, List<Shown> shown) {
        StringBuilder text = new StringBuilder(reply == null ? "" : reply.trim());
        for (Shown result : shown) {
            if (!result.fromBoris() || result.update.state != State.COMPLETED || !carriesOver(text.toString(), result.update.detail)) continue;
            Matcher links = LINK.matcher(result.update.detail);
            String first = null;
            boolean kept = false;
            while (links.find()) {
                String link = links.group().replaceFirst("[/.,;:!?]+$", "");
                if (first == null) first = link;
                kept |= text.indexOf(link) >= 0;
            }
            if (first != null && !kept) text.append(" ([").append(first.replaceFirst("https?://(?:www\\.)?([^/?#]+).*", "$1")).append("](").append(first).append("))");
        }
        return text.toString();
    }

    /** Drops "(Boris confirms)" and the like when that agent wasn't asked this time and the user didn't mention them. */
    static String withoutFalseCredit(String answer, String asked, List<ArcHarness.Result> results) {
        String text = answer;
        for (String agent : new String[]{"Boris", "Hermes"}) {
            if (Pattern.compile("(?i)\\b" + agent + "\\b").matcher(asked).find()) continue;
            boolean answered = false;
            for (ArcHarness.Result result : results) answered |= result.tool != null && result.update.state == State.COMPLETED
                    && result.tool != ArcHarness.Tool.WEB_LOOKUP && (result.tool == ArcHarness.Tool.BORIS_LOOKUP) == agent.equals("Boris");
            if (answered) continue;
            text = text.replaceAll("[ \\t]*\\([^()\\n]*\\b" + agent + "\\b[^()\\n]*\\)", "")
                    .replaceAll("(?:(?<=[.!?])[ \\t]+|^)" + agent + " (?:also |just |has )?(?:confirm|agree|verif|check|back)[^.!?\\n]*[.!?]?", "");
        }
        return text.trim().isEmpty() ? answer : text.trim();
    }

    /** Whether a reply repeats enough of a result's own words and numbers to replace it; "Done." doesn't. */
    private static boolean carriesOver(String reply, String detail) {
        java.util.Set<String> facts = facts(detail), kept = facts(reply);
        int found = 0;
        for (String fact : facts) if (kept.contains(fact)) found++;
        return found >= Math.min(4, (facts.size() + 3) / 4);
    }

    private static java.util.Set<String> facts(String text) {
        java.util.Set<String> facts = new java.util.HashSet<>();
        // A link and the site name it's shown as say where, not what.
        String said = LINK.matcher(text).replaceAll(" ").replaceAll("\\[[\\w-]+(?:\\.[\\w-]+)+]", " ");
        Matcher words = FACT.matcher(said.toLowerCase(java.util.Locale.ROOT));
        while (words.find()) facts.add(words.group().replaceFirst("(?<=\\d)\\.0+$", ""));
        return facts;
    }

    // Numbers, and words long enough to mean something.
    private static final Pattern FACT = Pattern.compile("\\d+(?:[.,:]\\d+)*|\\p{L}{4,}");

    private static final Pattern OFFER = Pattern.compile("(?is)(?<=[.!?…)])\\s+(?:just |and )?(?:let me know|feel free|tell me if you|"
            + "if you(?:'d like| want| need| have)[^.!?]*,? (?:let me know|just ask))[^.!?\\n]*[.!?]?\\s*$");

    /** Drops a closing "Let me know if you need anything else", which models add even when asked not to. */
    static String withoutOffer(String answer) { return OFFER.matcher(answer).replaceFirst(""); }

    private static final Pattern SUGGESTION = Pattern.compile("(?:\\n\\s*|(?<=[.!?)])\\s+)>>\\s*([^\\n]*)\\s*$");

    /** The follow-up the planner put on the last line, or empty. Tapping it sends it, so only short plain words count. */
    static String suggestionIn(String answer) {
        Matcher line = SUGGESTION.matcher(answer);
        if (!line.find()) return "";
        String text = line.group(1).trim().replaceAll("^[\"“]|[\"”]$", "");
        // Models sometimes put their own question to the user here.
        if (text.matches("(?i).*\\byou(?:r|'re|’re)?\\b.*") && !text.matches("(?i)(?:can|could|will|would) you\\b.*")) return "";
        return text.matches("[\\p{L}\\p{N}][\\p{L}\\p{N} ,.'’?!-]{1,39}") && !ArcHarness.privateRequest(text) ? text : "";
    }

    static String withoutSuggestion(String answer) { return SUGGESTION.matcher(answer).replaceFirst("").trim(); }

    private static final Pattern LINK = Pattern.compile("https?://[^\\s<>|()\\[\\]]+");

    private static boolean startsWithNote(String text) {
        for (String note : NOTES) if (text.startsWith(note)) return true;
        return false;
    }

    // A leading evidence note or warning and the blank line after it; it qualifies the claims that follow.
    private static String preambleOf(String text) {
        if (!startsWithNote(text)) return null;
        int end = text.indexOf("\n\n");
        return end < 0 ? null : text.substring(0, end + 2);
    }

    // The head and its separator, if the text starts with one of Arc's result heads.
    private static String headOf(String text) {
        for (String head : HEADS) {
            if (!text.startsWith(head + " ") && !text.startsWith(head + "\n")) continue;
            // A Boris head carries the lookup it answers, "(weather in Paris)", which clipping keeps with it.
            Matcher subject = SUBJECT.matcher(text).region(head.length() + 1, text.length());
            return subject.lookingAt() ? text.substring(0, subject.end()) : text.substring(0, head.length() + 1);
        }
        return null;
    }

    /**
     * Saves only what the transcript lacks, and speaks everything the user has not yet heard. Results shown during
     * the turn were never spoken, so speech reads each with its head, then the new final text; a verification
     * warning is read immediately before the Boris claim it qualifies. Results are shortened first so the final text
     * and any warning always fit within {@link #SPEECH_LIMIT}.
     */
    static Reply finalReply(String reply, List<Shown> shown) {
        String text = reply == null ? "" : reply.trim();
        if (shown.isEmpty()) return new Reply(text.isEmpty() ? null : text, speakable(text));
        // Removing one result can bring another's repeat to the start of the reply, so repeat until nothing changes.
        String saved = text, previous;
        do {
            previous = saved;
            for (Shown result : shown) saved = remove(saved, result);
        } while (!saved.equals(previous));
        saved = saved.trim();
        // A leading evidence note or warning qualifies Boris's answers, so it is read just before them.
        String lead = leadingNote(saved);
        String leadSpoken = lead == null ? "" : speakable(lead);
        String rest = speakable(lead == null ? saved : saved.substring(lead.length()));
        // Speech follows the chat from top to bottom: each result as it appeared, then the new final text. Only the
        // note moves, to the front, so it is always heard before the claims it qualifies.
        List<String> results = new ArrayList<>();
        for (Shown result : shown) results.add(speakable(result.message));
        // The final text and note are always kept, measured as speech reads them, after rendering. Results
        // then share what's left, short ones giving their unused room to long ones, down to their head alone.
        int available = SPEECH_LIMIT - rest.length() - leadSpoken.length() - OMITTED.length() - 2 * (results.size() + 3);
        int[] budgets = share(results, available);
        List<String> parts = new ArrayList<>();
        addSpoken(parts, leadSpoken);
        boolean omitted = false;
        for (int i = 0; i < results.size(); i++) {
            // With a leading note already warning about Boris's answers, an unchecked head that doesn't fit is dropped.
            String excerpt = excerpt(results.get(i), budgets[i], leadSpoken.isEmpty());
            omitted |= excerpt.isEmpty();
            addSpoken(parts, excerpt);
        }
        addSpoken(parts, rest);
        // A result left out of speech is still in the transcript; say so, since the cap's own notice won't fire.
        if (omitted) parts.add(OMITTED);
        return new Reply(saved.isEmpty() ? null : saved, String.join("\n\n", parts).trim());
    }

    // The note paragraph at the start of a reply, if it opens with one of Arc's evidence notes or warnings.
    private static String leadingNote(String text) {
        if (!startsWithNote(text)) return null;
        int end = text.indexOf("\n\n");
        return end < 0 ? text : text.substring(0, end);
    }

    // Splits a budget so texts that fit keep their full length and the rest share the remainder equally.
    private static int[] share(List<String> texts, int available) {
        int[] budgets = new int[texts.size()];
        Integer[] order = new Integer[texts.size()];
        for (int i = 0; i < order.length; i++) order[i] = i;
        Arrays.sort(order, (a, b) -> texts.get(a).length() - texts.get(b).length());
        int remaining = Math.max(0, available);
        for (int k = 0; k < order.length; k++) {
            int i = order[k];
            budgets[i] = Math.min(texts.get(i).length(), remaining / (order.length - k));
            remaining -= budgets[i];
        }
        return budgets;
    }

    /** Text as Android TTS will read it: rendered Markdown without bare links. Render once; never re-render. */
    static String speakable(String text) {
        return ArcReplyFormat.parse(text).text.replaceAll("https?://\\S+", "").trim();
    }

    private static void addSpoken(List<String> parts, String text) {
        if (!text.isEmpty()) parts.add(text);
    }

    // Shortens spoken text at a word boundary, keeping its head; with too little room, only the head is read, so the
    // listener still hears who answered and whether it was checked; with less, it is left out of speech. The full
    // text always stays in the transcript.
    private static String excerpt(String text, int max, boolean keepUnchecked) {
        if (text.length() <= max) return text;
        String prefix = headOf(text);
        String head = prefix == null ? "" : prefix.trim();
        if (max < head.length() + 24 + MORE.length()) {
            String alone = head.isEmpty() ? "" : (head.endsWith(":") ? head.substring(0, head.length() - 1) : head) + ", it's in our chat.";
            // An unchecked label may be the only warning on a claim the synthesis repeats, so it is always read,
            // even if that leaves the end of the synthesis to the speech cap.
            return alone.length() <= max || keepUnchecked && head.startsWith(UNCHECKED_HEAD) ? alone : "";
        }
        // A shortened result says so, since the speech cap's own notice won't fire on text that already fits.
        int room = max - MORE.length() - 1;
        int cut = text.lastIndexOf(' ', room - 1);
        return text.substring(0, cut > room / 2 ? cut : room - 1).trim() + "…" + MORE;
    }

    /** Removes every paragraph block that repeats this result, in any of the forms Arc renders it. */
    private static String remove(String text, Shown result) {
        Pattern leadIn = result.fromBoris() ? BORIS_LEAD_IN : HERMES_LEAD_IN;
        String out = removeBlock(text, result.message.trim(), Collections.singleton(""), leadIn);
        return removeBlock(out, result.update.detail.trim(), labels(result), leadIn);
    }

    // The exact labels the harness fallback, orchestrator reports and immediate delivery put before a result, for the
    // agent that produced it only: "Hermes replied: No." isn't a repeat of Boris's "No.".
    private static Set<String> labels(Shown result) {
        Set<String> labels = new HashSet<>();
        labels.add("");
        for (String head : HEADS) {
            if (head.startsWith(result.fromBoris() ? "Boris" : "Hermes")) {
                labels.add(head + " ");
                labels.add(head + "\n");
            }
        }
        labels.add(result.job.capability.agent + ": ");
        labels.add(result.fromBoris() ? "Boris: " : "Hermes: ");
        for (ArcHarness.Tool tool : ArcHarness.Tool.values()) {
            if ((tool == ArcHarness.Tool.BORIS_LOOKUP) == result.fromBoris()) labels.add(tool.id + ": ");
        }
        return labels;
    }

    // Tracks fences the way ArcReplyFormat does: a fence closes only with the same character, at least as many, and
    // nothing after it, so a ``` line inside a ~~~ example doesn't end it.
    private static boolean insideFence(String text, int at) {
        String open = "";
        for (String line : text.substring(0, at).split("\n", -1)) {
            Matcher marker = FENCE.matcher(line);
            if (!marker.matches()) continue;
            if (open.isEmpty()) open = marker.group(1);
            else if (marker.group(1).charAt(0) == open.charAt(0) && marker.group(1).length() >= open.length()
                    && marker.group(2).trim().isEmpty()) open = "";
        }
        return !open.isEmpty();
    }

    // A block starts at the text's start or after a blank line, and ends at its end or before a blank line.
    private static String removeBlock(String text, String block, Set<String> labels, Pattern leadIn) {
        if (block.isEmpty()) return text;
        int from = 0;
        while (true) {
            int at = text.indexOf(block, from);
            if (at < 0) return text;
            int start = text.lastIndexOf("\n\n", at);
            start = start < 0 ? 0 : start + 2;
            String before = text.substring(start, at);
            int end = at + block.length();
            // A one-line attributed repeat may be followed by its follow-up on the next line; that line is kept. A
            // line that continues the block (indented, a list item, a quote or a table row) belongs to it, so the
            // repeat stays.
            boolean attributed = (!before.isEmpty() || headOf(block) != null) && block.indexOf('\n') < 0;
            boolean endsBlock = end == text.length() || text.startsWith("\n\n", end)
                    || attributed && text.startsWith("\n", end) && !CONTINUATION.matcher(text.substring(end + 1)).lookingAt();
            // Blank lines inside a code fence aren't paragraph boundaries; never cut a line out of a code example.
            // A repeat introduced by a paragraph ending in a colon ("The following claim is false:") is the subject of
            // that text, so it stays.
            String previous = text.substring(0, start).replaceAll("\\s+$", "");
            int line = previous.lastIndexOf('\n') + 1;
            boolean afterLeadIn = leadIn.matcher(previous.substring(line) + "\n").matches();
            // A lead-in line ("Boris said:") is removed with the repeat it introduces, so it never attributes what follows.
            // Arc's own note is not planner prose: the paragraph after it opens the planner's reply.
            boolean opening = previous.trim().isEmpty() || previous.equals(UNVERIFIED_NOTE) || previous.equals(NOT_CHECKED_NOTE)
                    || previous.equals(STOPPED_UNCHECKED_NOTE);
            // An unlabelled repeat further down may be quoted by the prose around it ("Here is what he said.", then a
            // correction), so only one opening the reply, or following an exact lead-in, is removed.
            boolean unlabelled = before.isEmpty() && headOf(block) == null;
            if (insideFence(text, at) || previous.endsWith(":") && !afterLeadIn
                    || unlabelled && !opening && !afterLeadIn) {
                from = at + 1;
                continue;
            }
            // A one-line lead-in such as "Here's what Boris found:" goes with the result it introduces.
            boolean introduced = !labels.contains(before) && leadIn.matcher(before).matches();
            if (!labels.contains(before) && !introduced || !endsBlock) {
                from = at + 1;
                continue;
            }
            String head = (afterLeadIn ? previous.substring(0, line) : previous).replaceAll("\\s+$", "");
            String tail = text.substring(end).replaceAll("^\\s+", "");
            text = head.isEmpty() ? tail : tail.isEmpty() ? head : head + "\n\n" + tail;
            from = 0;
        }
    }
}
