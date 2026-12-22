package dev.horizon.voice;

import java.io.IOException;

final class DesktopResultLabel {
    private DesktopResultLabel() { }

    static String checked(String key, String raw) throws IOException {
        String value = raw.trim();
        boolean hardware = "cpu".equals(key) || "gpu".equals(key);
        int limit = hardware ? 160 : 80;
        if (raw.chars().anyMatch(Character::isISOControl) || value.length() > limit
                // Laptops can report two graphics chips separated by a semicolon.
                || !(hardware ? value.replace(';', ',') : value).matches("[\\p{L}\\p{N}][\\p{L}\\p{N} ._()#@/+\\[\\]&,'’®™-]*")
                || value.contains("](") || value.contains("][")) throw new IOException();
        return value;
    }
}
