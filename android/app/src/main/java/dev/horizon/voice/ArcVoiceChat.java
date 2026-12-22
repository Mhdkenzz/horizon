package dev.horizon.voice;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.function.Function;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Rules for spoken conversation that need no Android classes: phrasing, pacing and when to stop. */
final class ArcVoiceChat {
    /** Added to the planner's instructions when the user is talking rather than reading. */
    static final String STYLE = " The user is in a live voice conversation and hears your answer read aloud. "
            + "Reply the way a person would say it: one to three short sentences, no lists, headings, code or raw links "
            + "unless asked. Name a source in words. Keep every warning about unverified claims.";
    /** Listening attempts that hear nothing before the microphone rests. */
    static final int MAX_SILENT = 3;

    private static final int MIN_CHUNK = 24;
    private static final int MAX_CHUNK = 220;
    private static final float QUIET = .01f;

    private ArcVoiceChat() { }

    /** True when the whole utterance asks to end the conversation, so "stop the music" is still a request. */
    static boolean endsChat(String heard) {
        String text = heard.toLowerCase(Locale.ROOT).replace('’', '\'').replaceAll("[^a-z' ]", " ")
                .trim().replaceAll(" +", " ");
        return text.matches("(?:ok(?:ay)? |thanks |thank you )?"
                + "(?:stop|stop listening|good ?bye|bye|bye bye|that's all|end (?:the |this )?(?:voice )?(?:chat|call|conversation))"
                + "(?: arc| thanks| thank you| for now)?");
    }

    /**
     * Splits a reply into the pieces that are synthesized one at a time, so speech starts after the first sentence
     * instead of the whole reply. Fragments join their neighbour; long sentences break at a comma or space.
     */
    static List<String> sentences(String text) {
        List<String> parts = new ArrayList<>();
        StringBuilder pending = new StringBuilder();
        for (String piece : text.split("(?<=[.!?…][\"')\\]]?)\\s+|\\s*\\n\\s*")) {
            String sentence = piece.replaceFirst("^[•\\-*]\\s+", "").trim();
            // Emoji and stray symbols have no pronunciation.
            sentence = sentence.replaceAll("[\\p{So}\\p{Cs}\\uFE0F\\u200D]", "").replaceAll("\\s+", " ").trim();
            if (sentence.codePoints().noneMatch(Character::isLetterOrDigit)) continue;
            if (!sentence.matches(".*[.!?…:;,][\"')\\]]?$")) sentence += ".";
            if (pending.length() > 0) pending.append(' ');
            pending.append(sentence);
            if (pending.length() < MIN_CHUNK) continue;
            addBounded(parts, pending.toString());
            pending.setLength(0);
        }
        if (pending.length() > 0) addBounded(parts, pending.toString());
        return parts;
    }

    private static void addBounded(List<String> parts, String text) {
        while (text.length() > MAX_CHUNK) {
            int cut = Math.max(text.lastIndexOf(", ", MAX_CHUNK - 2), text.lastIndexOf("; ", MAX_CHUNK - 2)) + 1;
            if (cut < MIN_CHUNK) cut = text.lastIndexOf(' ', MAX_CHUNK);
            if (cut < MIN_CHUNK) cut = MAX_CHUNK;
            parts.add(text.substring(0, cut).trim());
            text = text.substring(cut).trim();
        }
        if (!text.isEmpty()) parts.add(text);
    }

    private static final String[] SMALL = {"zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
            "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"};
    private static final String[] TENS = {"", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"};
    private static final Pattern MONEY = Pattern.compile("\\$(\\d[\\d,]*)(?:\\.(\\d{2})(?!\\d)|(\\.\\d+))?( (?:thousand|million|billion|trillion))?");
    private static final Pattern CLOCK = Pattern.compile("(?<![\\d:])([01]?\\d|2[0-3]):([0-5]\\d)(?![\\d:])");
    private static final Pattern DOTTED = Pattern.compile("(?<![\\d.])(\\d+)((?:\\.\\d+)+)");
    private static final Pattern SCORE = Pattern.compile("(?<![\\d/])(\\d{1,4})/(\\d{1,4})(?![\\d/])");
    // Shorter plain integers, including years, are read correctly as they are.
    private static final Pattern LARGE = Pattern.compile("(?<![\\d/.,-])(?:\\d{1,3}(?:,\\d{3})+|\\d{5,12})(?![\\d/]|[.,-]\\d)");
    private static final Pattern MONTH = Pattern.compile("\\b(Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\\b\\.?(?= \\d)");
    private static final List<String> MONTHS = List.of("January", "February", "March", "April", "June", "July",
            "August", "September", "October", "November", "December");

    /**
     * Spells out what the voice model misreads as digits and symbols: prices, clock times, decimals, versions,
     * scores and degrees. Only the audio changes; the transcript keeps the original text.
     */
    static String pronounce(String text) {
        text = replace(MONEY, text, m -> {
            String unit = m.group(4) == null ? "" : m.group(4);
            String whole = number(m.group(1).replace(",", ""));
            if (m.group(3) != null) return whole + digits(m.group(3)) + unit + " dollars";
            if (m.group(2) != null && !unit.isEmpty()) return whole + digits("." + m.group(2)) + unit + " dollars";
            String dollars = whole + unit + (whole.equals("one") && unit.isEmpty() ? " dollar" : " dollars");
            return m.group(2) == null || m.group(2).equals("00") ? dollars : dollars + " and " + number(m.group(2)) + " cents";
        });
        text = replace(LARGE, text, m -> number(m.group().replace(",", "")));
        text = replace(CLOCK, text, m -> {
            int minute = Integer.parseInt(m.group(2));
            return number(m.group(1)) + (minute == 0 ? "" : (minute < 10 ? " oh " : " ") + number(m.group(2)));
        });
        text = replace(DOTTED, text, m -> number(m.group(1)) + digits(m.group(2)));
        text = replace(SCORE, text, m -> Integer.parseInt(m.group(1)) <= Integer.parseInt(m.group(2))
                ? number(m.group(1)) + " out of " + number(m.group(2)) : number(m.group(1)) + " " + number(m.group(2)));
        text = replace(MONTH, text, m -> {
            for (String month : MONTHS) if (month.startsWith(m.group(1).substring(0, 3))) return month;
            return m.group();
        });
        return text.replaceAll("\\s*°\\s*C\\b", " degrees Celsius").replaceAll("\\s*°\\s*F\\b", " degrees Fahrenheit")
                .replaceAll("\\s*°", " degrees").replaceAll("(?<=\\d)\\s?GB\\b", " gigabytes")
                .replaceAll("(?<=\\d)\\s?MB\\b", " megabytes").replaceAll("(?<=\\d)\\s?TB\\b", " terabytes")
                .replace(" & ", " and ");
    }

    private static String replace(Pattern pattern, String text, Function<Matcher, String> spoken) {
        Matcher matcher = pattern.matcher(text);
        StringBuffer out = new StringBuffer();
        while (matcher.find()) matcher.appendReplacement(out, Matcher.quoteReplacement(spoken.apply(matcher)));
        return matcher.appendTail(out).toString();
    }

    private static String number(String digits) {
        if (digits.length() > 12) return digits;
        return number(Long.parseLong(digits));
    }

    private static String number(long value) {
        if (value < 20) return SMALL[(int) value];
        if (value < 100) return TENS[(int) value / 10] + (value % 10 == 0 ? "" : "-" + SMALL[(int) value % 10]);
        long[] sizes = {1_000_000_000, 1_000_000, 1000, 100};
        String[] names = {" billion", " million", " thousand", " hundred"};
        for (int i = 0; i < sizes.length; i++) {
            if (value < sizes[i]) continue;
            long rest = value % sizes[i];
            return number(value / sizes[i]) + names[i] + (rest == 0 ? "" : " " + number(rest));
        }
        throw new AssertionError();
    }

    /** ".14.2" as "point fourteen point two"; a leading zero is read digit by digit. */
    private static String digits(String dotted) {
        StringBuilder spoken = new StringBuilder();
        boolean version = dotted.indexOf('.', 1) > 0;
        for (String group : dotted.substring(1).split("\\.")) {
            spoken.append(" point");
            if (version && !group.startsWith("0")) spoken.append(' ').append(number(group));
            else for (char digit : group.toCharArray()) spoken.append(' ').append(SMALL[digit - '0']);
        }
        return spoken.toString();
    }

    /**
     * Converts a synthesized sentence for playback. The model pads each one with about half a second of silence on
     * both sides and speaks quietly, so this trims to a natural pause and raises the level without clipping.
     */
    static short[] playable(float[] samples, int rate) {
        int start = 0, end = samples.length;
        while (start < end && Math.abs(samples[start]) < QUIET) start++;
        while (end > start && Math.abs(samples[end - 1]) < QUIET) end--;
        if (start == end) return new short[0];
        int margin = rate / 25;
        start = Math.max(0, start - margin);
        end = Math.min(samples.length, end + margin);
        float peak = 0f;
        for (int i = start; i < end; i++) peak = Math.max(peak, Math.abs(samples[i]));
        float gain = Math.min(1.8f, .95f / peak);
        short[] pcm = new short[end - start + rate / 6];
        for (int i = start; i < end; i++) pcm[i - start] = (short) (samples[i] * gain * Short.MAX_VALUE);
        return pcm;
    }

    /** Loudness of one playback block as 0 to 1, for the avatar. */
    static float level(short[] pcm, int from, int count) {
        double sum = 0;
        for (int i = from; i < from + count; i++) sum += (double) pcm[i] * pcm[i];
        return count == 0 ? 0f : (float) Math.min(1.0, Math.sqrt(sum / count) / 6500.0);
    }
}
