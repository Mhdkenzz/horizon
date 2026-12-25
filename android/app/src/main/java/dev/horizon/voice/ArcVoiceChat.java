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

    private static final String GOODBYE = "(?:stop|stop listening|good ?bye|bye|bye bye|that's all|hang up(?: the (?:call|phone))?"
            + "|(?:end|stop|close|leave|finish|exit|quit) (?:the |this |our |my )?(?:voice )?(?:chat|call|conversation))";
    private static final String FILLER = "(?:(?:ok|okay|alright|well|yeah|yes|no|hey|arc|please|just|so|and|then|now|thanks|thank you"
            + "|i said|i want to|can you|could you) )*";

    /** True when the whole utterance asks to end the conversation, so "stop the music" is still a request. */
    static boolean endsChat(String heard) {
        String text = heard.toLowerCase(Locale.ROOT).replace('’', '\'').replaceAll("[^a-z' ]", " ")
                .trim().replaceAll(" +", " ");
        return (text + " ").matches("(?:" + FILLER + GOODBYE + " )+(?:(?:arc|thanks|thank you|for now|now|please|already) )*");
    }

    /**
     * What the user most likely said. The recognizer lists its guesses best first, but knows nothing about Arc, so a
     * later guess wins when it is a whole command of this app and the first is not. Nothing that needs a yes wins that way.
     */
    static String pick(List<String> guesses, List<String> channels) {
        if (guesses == null || guesses.isEmpty()) return "";
        for (String guess : guesses) {
            String fixed = correct(guess);
            int asHeard = commands(guess, channels), asFixed = commands(fixed, channels);
            if (asFixed > asHeard) return fixed;
            if (asHeard > 0) return guess.trim();
        }
        return guesses.get(0).trim();
    }

    /** Undoes mishearings and false starts seen in real calls. Used only where the result is a whole command. */
    private static String correct(String heard) {
        return heard.trim()
                .replaceAll("(?i)\\b(?:hang|hung|hand) (?:of|off|up|op|app)\\b", "hang up")
                .replaceFirst("(?i)^(?:(?:and|an|in) )+(?=(?:the |this )?(?:voice (?:chat|call)|call|conversation)[.!?]?$)", "end ")
                .replaceFirst("(?i)^(?:(?:start|make|create|add|open|a|new|um|uh|and|yeah|no|so|okay|i said),? )+"
                        + "(?=(?:create|make|add|start|open) (?:a |another )?(?:new )?channel\\b)", "");
    }

    /** How many commands of this app the words hold, or 0 when they are anything else. */
    private static int commands(String text, List<String> channels) {
        if (endsChat(text)) return 1;
        List<ArcAppControl.Action> actions = ArcAppControl.parse(text, channels);
        for (ArcAppControl.Action action : actions) if (action.kind.needsYes()) return 0;
        return actions.size();
    }

    /** Words the recognizer should lean towards, because it would otherwise hear everyday words that sound like them. */
    static ArrayList<String> vocabulary(List<String> channels) {
        ArrayList<String> words = new ArrayList<>(List.of("Arc", "Boris", "Hermes", "Horizon", "hang up", "end the call",
                "create a channel called", "switch to", "wake word", "laptop temperature", "maximize", "HDMI"));
        for (String channel : channels) if (words.size() < 60) words.add(channel);
        return words;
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
