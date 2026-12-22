package dev.horizon.voice;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/** Rules for spoken conversation that need no Android classes: phrasing, pacing and when to stop. */
final class ArcVoiceChat {
    /** Added to the planner's instructions when the user is talking rather than reading. */
    static final String STYLE = " The user is in a live voice conversation and hears your answer read aloud. "
            + "Reply the way a person would say it: one to three short sentences, no lists, headings, code or raw links "
            + "unless asked. Name a source in words. Keep every warning about unverified claims.";
    /** Listening attempts that hear nothing before the microphone rests. */
    static final int MAX_SILENT = 3;

    private static final int MIN_CHUNK = 24;
    private static final int MAX_CHUNK = 160;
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
            sentence = sentence.replaceAll("[\\p{So}\\p{Cs}\\uFE0F\\u200D&&[^°]]", "").replaceAll("\\s+", " ").trim();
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

    /**
     * Converts a synthesized sentence for playback. The model pads each one with silence on both sides and
     * speaks quietly, so this trims to a natural pause and raises the level without clipping.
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
        float gain = Math.min(2.2f, .95f / peak);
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
