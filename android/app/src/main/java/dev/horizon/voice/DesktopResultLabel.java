package dev.horizon.voice;

import java.io.IOException;

final class DesktopResultLabel {
    private DesktopResultLabel() { }

    static String checked(String raw) throws IOException {
        String value = raw.trim();
        if (raw.chars().anyMatch(Character::isISOControl) || value.length() > 80
                || !value.matches("[\\p{L}\\p{N}][\\p{L}\\p{N} ._()#@/+\\[\\]-]*")
                || value.contains("](") || value.contains("][")) throw new IOException();
        return value;
    }
}
