package dev.horizon.voice;

import java.util.Locale;

final class WakeWordPhrase {
    static final String NAME = "Arc";
    static final String GREETING = "Hi, I'm Arc. What can I help you with?";

    private WakeWordPhrase() { }

    static boolean matches(String keyword) {
        if (keyword == null) return false;
        String normalized = keyword.replaceAll("[^A-Za-z]", "").toLowerCase(Locale.ROOT);
        return "arc".equals(normalized);
    }
}
