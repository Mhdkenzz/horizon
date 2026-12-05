package dev.horizon.voice;

import android.test.InstrumentationTestCase;

public final class WakeWordPhraseTest extends InstrumentationTestCase {
    public void testArcMatchesCaseInsensitivelyAndAsModelTokens() throws Exception {
        assertTrue(WakeWordPhrase.matches("Arc"));
        assertTrue(WakeWordPhrase.matches("ARC"));
        assertTrue(WakeWordPhrase.matches("▁A R C"));
    }

    public void testSimilarWordsDoNotTriggerArc() throws Exception {
        assertFalse(WakeWordPhrase.matches("arcade"));
        assertFalse(WakeWordPhrase.matches("an arc"));
        assertFalse(WakeWordPhrase.matches(""));
        assertFalse(WakeWordPhrase.matches(null));
    }
}
