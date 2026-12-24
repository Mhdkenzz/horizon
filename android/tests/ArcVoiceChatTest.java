package dev.horizon.voice;

import java.util.List;

public final class ArcVoiceChatTest {
    public static void main(String[] args) {
        endsOnlyOnAWholeGoodbye();
        hearsCommandsBehindAWrongFirstGuess();
        splitsRepliesForEarlyPlayback();
        preparesAudio();
        System.out.println("Arc voice chat tests passed");
    }

    private static void endsOnlyOnAWholeGoodbye() {
        for (String heard : new String[]{"Stop", "goodbye Arc", "Okay, bye!", "That’s all, thanks", "end the call", "Stop listening.", "Hang up.", "hang up the phone", "close the call",
                "yeah hang up the call", "I said hang up the call hang up"}) {
            check(ArcVoiceChat.endsChat(heard), "end on: " + heard);
        }
        for (String heard : new String[]{"stop the music on my laptop", "how do I say goodbye in French", "", "is that all", "hang up the picture"}) {
            check(!ArcVoiceChat.endsChat(heard), "keep talking on: " + heard);
        }
    }

    private static void hearsCommandsBehindAWrongFirstGuess() {
        List<String> channels = List.of("Gym");
        check("hang up".equals(ArcVoiceChat.pick(List.of("hung up", "hang up"), channels)), "a goodbye among the guesses counts");
        check("create a channel called Test".equals(ArcVoiceChat.pick(
                List.of("create a chapel called Test", "create a channel called Test"), channels)), "so does an app command");
        check("tell me a joke".equals(ArcVoiceChat.pick(List.of("tell me a joke ", "tell me a jock"), channels)), "otherwise the first guess stands");
        check("the lead Jim channel".equals(ArcVoiceChat.pick(List.of("the lead Jim channel", "delete Gym channel"), channels)),
                "a guess never deletes anything");
        // Heard in a real call.
        check("end voice chat".equals(ArcVoiceChat.pick(List.of("and voice chat"), channels)), "and for end");
        check("end voice chat".equals(ArcVoiceChat.pick(List.of("and and voice chat"), channels)), "a repeated and");
        check(ArcVoiceChat.endsChat(ArcVoiceChat.pick(List.of("yeah hang of the call"), channels)), "of for up");
        String made = ArcVoiceChat.pick(List.of("start a make create a new channel called test and then hang of"), channels);
        check("create a new channel called test and then hang up".equals(made), "a false start");
        check(ArcAppControl.parse(made, channels).size() == 2, "both parts are commands");
        check("hand off the report and voice chat".equals(ArcVoiceChat.pick(List.of("hand off the report and voice chat"), channels)),
                "other requests keep their words");
        check(ArcVoiceChat.pick(null, channels).isEmpty(), "nothing heard");
        check(ArcVoiceChat.vocabulary(channels).contains("Gym"), "channel names are known words");
    }

    private static void splitsRepliesForEarlyPlayback() {
        equal(List.of("Your laptop is online right now, and it has been up for about three days.", "The GPU is at 61.5 degrees, which is normal. "
                        + "Nothing needs your attention."),
                ArcVoiceChat.sentences("Your laptop is online right now, and it has been up for about three days. The GPU is at 61.5 degrees, "
                        + "which is normal. Nothing needs your attention."), "split sentences, not decimals");
        equal(List.of("Sure. I can open Calculator for you."), ArcVoiceChat.sentences("Sure. I can open Calculator for you."),
                "join a fragment to its neighbour");
        String first = "Bitcoin is at ninety seven thousand two hundred and fifty dollars today.";
        equal(List.of(first + " Boris couldn't verify it."), ArcVoiceChat.sentences(first + " Boris couldn't verify it."),
                "never leave a short last sentence on its own");
        equal(List.of("Here is what I found today: First option here. Second option over there."),
                ArcVoiceChat.sentences("Here is what I found today:\n• First option here\n\n• Second option over there 🎉"),
                "read list items without markers or emoji");
        equal(List.of(), ArcVoiceChat.sentences(" \n… 🎉 "), "say nothing when there is nothing to say");
        String words = "word ".repeat(200).trim();
        List<String> parts = ArcVoiceChat.sentences(words);
        check(parts.stream().allMatch(part -> part.length() <= 160), "bound long sentences");
        check((words + ".").equals(String.join(" ", parts)), "lose no words when splitting");
    }

    private static void preparesAudio() {
        float[] samples = new float[2000];
        for (int i = 800; i < 2000; i++) samples[i] = i % 2 == 0 ? .9f : -.9f;
        int start = ArcVoiceChat.speechStart(samples, 40);
        equal(760, start, "skip the silence before the first word");
        equal(0, ArcVoiceChat.speechStart(new float[] {.5f}, 40), "keep speech that starts at once");
        equal(500, ArcVoiceChat.speechStart(new float[500], 40), "find no speech in silence");
        short[] pcm = new ArcVoiceChat.Loudness().pcm(samples, start);
        equal(1240, pcm.length, "keep everything after the start");
        int peak = 0;
        for (short sample : pcm) peak = Math.max(peak, Math.abs(sample));
        check(peak > 15000 && peak <= Short.MAX_VALUE && pcm[41] < 0 && pcm[40] > 0, "raise the level without clipping");
        check(ArcVoiceChat.level(pcm, 100, 50) > .9f && ArcVoiceChat.level(pcm, 0, 20) == 0f, "report loudness");
        double calm = loudness(.1f), shouted = loudness(.5f);
        check(calm > .13 && calm < .15, "raise normal speech");
        check(shouted > calm && shouted < 3 * calm, "turn a shout down to a little above normal speech");
    }

    private static double loudness(float level) {
        float[] tone = new float[24_000];
        for (int i = 0; i < tone.length; i++) tone[i] = i / 100 % 2 == 0 ? level : -level;
        short[] pcm = new ArcVoiceChat.Loudness().pcm(tone, 0);
        double sum = 0;
        for (int i = 12_000; i < 24_000; i++) sum += Math.pow(pcm[i] / 32767.0, 2);
        return Math.sqrt(sum / 12_000);
    }

    private static void equal(Object expected, Object actual, String message) {
        check(expected.equals(actual), message + "\n  expected: " + expected + "\n  actual:   " + actual);
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
