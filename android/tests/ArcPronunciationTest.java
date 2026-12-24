package dev.horizon.voice;

public final class ArcPronunciationTest {
    public static void main(String[] args) {
        String[][] numbers = {
                {"The GPU is at 61°C.", "The GPU is at sixty one degrees Celsius."},
                {"It costs $5.20 or $1,205.", "It costs five dollars and twenty cents or one thousand two hundred and five dollars."},
                {"Bitcoin is at $97,250, up 3%.", "Bitcoin is at ninety seven thousand two hundred and fifty dollars, up three percent."},
                {"About $2.5 million, not £1.", "About two point five million dollars, not one pound."},
                {"Meet at 3:45 PM or 10:00 or 9:05.", "Meet at three forty five PM or ten or nine oh five."},
                {"Python 3.14.2 beats 3.05.", "Python three point fourteen point two beats three point zero five."},
                {"Up 1,234.56 to 1,234,567.5, not 3, 4.5.", "Up one thousand two hundred and thirty four point five six to one million two hundred and thirty four thousand five hundred and sixty seven point five, not three, four point five."},
                {"It scored 8/20, open 24/7.", "It scored eight out of twenty, open twenty four seven."},
                {"Due Dec 24, 2026, or the 3rd.", "Due December twenty four, twenty twenty six, or the third."},
                {"14 GB free, 85% used, 97,250 stars.", "fourteen gigabytes free, eighty five percent used, ninety seven thousand two hundred and fifty stars."},
                {"Wait 3-5 days at -4 since 2004.", "Wait three to five days at minus four since two thousand and four."},
                {"PR 39 is open.", "P R thirty nine is open."},
                {"Agent 007 & Qwen 4B", "Agent zero zero seven and Qwen four B"},
                {"See \"python.org\" (Wi-Fi) — now.", "See python dot org, Wi Fi, now."},
                {"Hermes’s café, though... it’s OK!", "Hermes’s café, though... it’s OK."},
                {"Sure! \"Great!\" Really?! Yes!!", "Sure. Great. Really? Yes."},
        };
        for (String[] pair : numbers) equal(pair[1], ArcPronunciation.spoken(pair[0]));
        System.out.println("Arc pronunciation tests passed");
    }

    private static void equal(String expected, String actual) {
        if (!expected.equals(actual)) throw new AssertionError("expected: " + expected + "\n  actual:   " + actual);
    }
}
