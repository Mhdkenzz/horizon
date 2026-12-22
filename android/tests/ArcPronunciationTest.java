package dev.horizon.voice;

import java.util.Set;

public final class ArcPronunciationTest {
    private static final Set<String> KNOWN = Set.of("open", "router", "is", "it", "a", "the", "face", "hugging", "nasa",
            "cafe", "ok", "hermes", "you", "http", "server", "four", "python", "dot", "org", "see", "wi", "fi", "now");

    public static void main(String[] args) {
        String[][] numbers = {
                {"The GPU is at 61°C.", "The GPU is at sixty one degrees Celsius."},
                {"It costs $5.20 or $1,205.", "It costs five dollars and twenty cents or one thousand two hundred and five dollars."},
                {"About $2.5 million, not £1.", "About two point five million dollars, not one pound."},
                {"Meet at 3:45 PM or 10:00 or 9:05.", "Meet at three forty five PM or ten or nine oh five."},
                {"Python 3.14.2 beats 3.05.", "Python three point fourteen point two beats three point zero five."},
                {"It scored 8/20, open 24/7.", "It scored eight out of twenty, open twenty four seven."},
                {"Due Dec 24, 2026, or the 3rd.", "Due December twenty four, twenty twenty six, or the third."},
                {"14 GB free, 85% used, 97,250 stars.", "fourteen gigabytes free, eighty five percent used, ninety seven thousand two hundred and fifty stars."},
                {"Wait 3-5 days at -4 since 2004.", "Wait three to five days at minus four since two thousand and four."},
                {"Agent 007 & Qwen 4B", "Agent zero zero seven and Qwen four B"},
        };
        for (String[] pair : numbers) equal(pair[1], tidy(ArcPronunciation.numbers(pair[0])));
        String[][] words = {
                {"OpenRouter is OK.", "Open Router is OK."},
                {"HuggingFace, huggingface", "Hugging Face, hugging face"},
                {"NASA, US, IT, it", "NASA, zzu zzs, zzi zzt, it"},
                {"GPUs", "zzg zzp zzu zzown"},
                {"Hermes’s café", "Hermes zzowns cafe"},
                {"A 4B", "a four zzb"},
                {"xqz", "zzx zzq zzz"},
                {"See \"python.org\" (Wi-Fi) — now.", "See python dot org, Wi Fi, now."},
                {"HTTPServer", "HTTP Server"},
        };
        for (String[] pair : words) equal(pair[1], ArcPronunciation.pronounce(pair[0], KNOWN));
        System.out.println("Arc pronunciation tests passed");
    }

    private static String tidy(String text) { return text.replaceAll(" +", " ").replaceAll(" (?=[.,])", "").trim(); }

    private static void equal(String expected, String actual) {
        if (!expected.equals(actual)) throw new AssertionError("expected: " + expected + "\n  actual:   " + actual);
    }
}
