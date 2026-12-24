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

    private static final int MIN_CHUNK = 60;
    private static final int MAX_CHUNK = 160;
    private static final float GAIN = 1.4f;
    private static final int RATE = 24_000;
    private static final float LOUD = .22f;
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
     * Splits a reply into the pieces that are spoken one at a time. A short sentence on its own sounds flat, so it
     * joins its neighbour; long sentences break at a comma or space.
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
        if (pending.length() == 0) return parts;
        int last = parts.size() - 1;
        if (last >= 0 && parts.get(last).length() + 1 + pending.length() <= MAX_CHUNK) parts.set(last, parts.get(last) + " " + pending);
        else addBounded(parts, pending.toString());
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

    /** Converts one sentence of model audio for playback, piece by piece, turning down words the voice shouts. */
    static final class Loudness {
        private static final float ATTACK = 1f / (.01f * RATE), RELEASE = 1f / (.12f * RATE);
        private float power;

        short[] pcm(float[] samples, int from) {
            short[] pcm = new short[samples.length - from];
            for (int i = 0; i < pcm.length; i++) {
                float value = samples[from + i], square = value * value;
                power += (square - power) * (square > power ? ATTACK : RELEASE);
                float over = power / (LOUD * LOUD);
                // Above LOUD, 4 dB more from the model is about 1 dB more from the speaker.
                value *= over > 1 ? GAIN * (float) Math.pow(over, -.375) : GAIN;
                float size = Math.abs(value);
                // Peaks bend instead of clipping.
                if (size > .8f) value = Math.signum(value) * (.8f + .2f * (float) Math.tanh((size - .8f) / .2f));
                pcm[i] = (short) (value * Short.MAX_VALUE);
            }
            return pcm;
        }
    }

    /** Where speech starts, less a short margin, or the length when all of it is quiet. */
    static int speechStart(float[] samples, int margin) {
        for (int i = 0; i < samples.length; i++) if (Math.abs(samples[i]) >= QUIET) return Math.max(0, i - margin);
        return samples.length;
    }

    /** Loudness of one playback block as 0 to 1, for the avatar. */
    static float level(short[] pcm, int from, int count) {
        double sum = 0;
        for (int i = from; i < from + count; i++) sum += (double) pcm[i] * pcm[i];
        return count == 0 ? 0f : (float) Math.min(1.0, Math.sqrt(sum / count) / 6500.0);
    }
}
