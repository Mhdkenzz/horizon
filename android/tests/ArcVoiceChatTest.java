package dev.horizon.voice;

import java.util.List;

public final class ArcVoiceChatTest {
    public static void main(String[] args) {
        endsOnlyOnAWholeGoodbye();
        splitsRepliesForEarlyPlayback();
        pronouncesNumbersAndSymbols();
        trimsPaddingWithoutClipping();
        System.out.println("Arc voice chat tests passed");
    }

    private static void endsOnlyOnAWholeGoodbye() {
        for (String heard : new String[]{"Stop", "goodbye Arc", "Okay, bye!", "That’s all, thanks", "end the call", "Stop listening."}) {
            check(ArcVoiceChat.endsChat(heard), "end on: " + heard);
        }
        for (String heard : new String[]{"stop the music on my laptop", "how do I say goodbye in French", "", "is that all"}) {
            check(!ArcVoiceChat.endsChat(heard), "keep talking on: " + heard);
        }
    }

    private static void splitsRepliesForEarlyPlayback() {
        equal(List.of("Your laptop is online right now.", "The GPU is at 61.5 degrees, which is normal."),
                ArcVoiceChat.sentences("Your laptop is online right now. The GPU is at 61.5 degrees, which is normal."), "split sentences, not decimals");
        equal(List.of("Sure. I can open Calculator for you."), ArcVoiceChat.sentences("Sure. I can open Calculator for you."),
                "join a fragment to its neighbour");
        equal(List.of("Here is what I found today:", "First option here. Second option over there."),
                ArcVoiceChat.sentences("Here is what I found today:\n• First option here\n\n• Second option over there 🎉"),
                "read list items without markers or emoji");
        equal(List.of(), ArcVoiceChat.sentences(" \n… 🎉 "), "say nothing when there is nothing to say");
        String words = "word ".repeat(200).trim();
        List<String> parts = ArcVoiceChat.sentences(words);
        check(parts.stream().allMatch(part -> part.length() <= 220), "bound long sentences");
        check((words + ".").equals(String.join(" ", parts)), "lose no words when splitting");
    }

    private static void pronouncesNumbersAndSymbols() {
        String[][] cases = {
                {"The GPU is at 61°C.", "The GPU is at 61 degrees Celsius."},
                {"It costs $5.20 or $1,200.", "It costs five dollars and twenty cents or one thousand two hundred dollars."},
                {"About $2.5 million, not $1.", "About two point five million dollars, not one dollar."},
                {"Meet at 3:45 PM or 10:00 or 9:05.", "Meet at three forty-five PM or ten or nine oh five."},
                {"Python 3.14.2 beats 3.05.", "Python three point fourteen point two beats three point zero five."},
                {"It scored 8/20, open 24/7.", "It scored eight out of twenty, open twenty-four seven."},
                {"Due 12/24/2026 or Dec 24.", "Due 12/24/2026 or December 24."},
                {"It has 97,250 stars, up from 1998.", "It has ninety-seven thousand two hundred fifty stars, up from 1998."},
                {"14 GB free in March 2026.", "14 gigabytes free in March 2026."},
        };
        for (String[] pair : cases) equal(pair[1], ArcVoiceChat.pronounce(pair[0]), "pronounce " + pair[0]);
    }

    private static void trimsPaddingWithoutClipping() {
        int rate = 1000;
        float[] samples = new float[2000];
        for (int i = 800; i < 1000; i++) samples[i] = i % 2 == 0 ? .9f : -.9f;
        short[] pcm = ArcVoiceChat.playable(samples, rate);
        equal(200 + 2 * 40 + 166, pcm.length, "keep a short margin and one natural pause");
        int peak = 0;
        for (short sample : pcm) peak = Math.max(peak, Math.abs(sample));
        check(peak > 30000 && peak < Short.MAX_VALUE, "raise the level without clipping");
        equal(0, ArcVoiceChat.playable(new float[500], rate).length, "drop silent audio");
        check(ArcVoiceChat.level(pcm, 100, 50) > .9f && ArcVoiceChat.level(pcm, 0, 20) == 0f, "report loudness");
    }

    private static void equal(Object expected, Object actual, String message) {
        check(expected.equals(actual), message + "\n  expected: " + expected + "\n  actual:   " + actual);
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
