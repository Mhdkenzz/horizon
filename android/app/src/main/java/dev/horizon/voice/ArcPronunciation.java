package dev.horizon.voice;

import java.util.List;
import java.util.function.Function;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Writes numbers, prices, dates and symbols the way a person says them, because the voice model garbles some of them.
 * Only the audio changes.
 */
final class ArcPronunciation {
    private static final String[] SMALL = {"zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
            "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"};
    private static final String[] TENS = {"", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"};
    private static final Pattern MONEY = Pattern.compile("([$€£])(\\d{1,3}(?:,\\d{3})+|\\d+)(?:\\.(\\d+))?( (?:thousand|million|billion|trillion)\\b)?");
    private static final Pattern CLOCK = Pattern.compile("(?<![\\d:])([01]?\\d|2[0-3]):([0-5]\\d)(?![\\d:])");
    private static final Pattern DOTTED = Pattern.compile("(?<![\\d.])(\\d{1,3}(?:,\\d{3})+|\\d+)((?:\\.\\d+)+)");
    private static final Pattern SCORE = Pattern.compile("(?<![\\d/])(\\d{1,4})/(\\d{1,4})(?![\\d/])");
    private static final Pattern RANGE = Pattern.compile("(?<![\\d-])(\\d+) ?[-–] ?(\\d+)(?![\\d-])");
    private static final Pattern YEAR = Pattern.compile("(?<![\\d,.])(1[1-9]|20)(\\d\\d)(?!\\d|[.,]\\d)");
    private static final Pattern ORDINAL = Pattern.compile("(?<!\\d)(\\d{1,3})(?:st|nd|rd|th)\\b");
    private static final Pattern INTEGER = Pattern.compile("\\d{1,3}(?:,\\d{3})+(?!\\d)|\\d+");
    private static final Pattern MONTH = Pattern.compile("\\b(Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\\b\\.?(?= \\d)");
    private static final Pattern UNIT = Pattern.compile("(?<=\\d) ?(GB|MB|TB|KB|GHz|MHz|km|kg|cm|mm|ms|W)\\b");
    private static final List<String> MONTHS = List.of("January", "February", "March", "April", "June", "July",
            "August", "September", "October", "November", "December");

    private ArcPronunciation() { }

    /** Spells numbers and symbols out. Exclamation marks go, because the voice shouts them. */
    static String spoken(String text) {
        return numbers(text.replaceAll("[!?]*\\?[!?]*", "?").replaceAll("!+(?=[\\s\"'”’)\\]]|$)", ".")).replaceAll("\\bPR\\b", "P R").replaceAll(" +", " ").replaceAll(" (?=[.,!?;:])", "").replaceAll(",(?=[.,!?;:])|^[ ,]+", "").trim();
    }

    private static String numbers(String text) {
        text = replace(MONTH, text, m -> {
            for (String month : MONTHS) if (month.startsWith(m.group(1).substring(0, 3))) return month;
            return m.group();
        });
        text = replace(UNIT, text, m -> " " + unit(m.group(1)));
        text = replace(MONEY, text, m -> {
            String name = m.group(1).equals("$") ? "dollar" : m.group(1).equals("€") ? "euro" : "pound";
            String whole = number(m.group(2).replace(",", "")), part = m.group(3), scale = m.group(4);
            if (part != null && (scale != null || part.length() != 2)) return whole + digits("." + part) + (scale == null ? "" : scale) + " " + name + "s";
            String amount = whole + (scale == null ? "" : scale) + " " + name + (whole.equals("one") && scale == null ? "" : "s");
            return part == null || part.equals("00") ? amount
                    : amount + " and " + number(Long.parseLong(part)) + (name.equals("pound") ? " pence" : " cents");
        });
        text = replace(CLOCK, text, m -> {
            int minute = Integer.parseInt(m.group(2));
            return number(m.group(1)) + (minute == 0 ? "" : (minute < 10 ? " oh " : " ") + number(minute));
        });
        text = replace(DOTTED, text, m -> number(m.group(1).replace(",", "")) + digits(m.group(2)));
        text = replace(SCORE, text, m -> Integer.parseInt(m.group(1)) <= Integer.parseInt(m.group(2))
                ? number(m.group(1)) + " out of " + number(m.group(2)) : number(m.group(1)) + " " + number(m.group(2)));
        text = replace(ORDINAL, text, m -> ordinal(number(m.group(1))));
        text = replace(RANGE, text, m -> m.group(1) + " to " + m.group(2));
        text = text.replaceAll("(?<![\\p{L}\\d])[-−](?=\\d)", "minus ");
        text = replace(YEAR, text, m -> {
            int rest = Integer.parseInt(m.group(2));
            if (m.group(1).equals("20") && rest < 10) return number(m.group());
            return number(m.group(1)) + (rest == 0 ? " hundred" : (rest < 10 ? " oh " : " ") + number(rest));
        });
        text = replace(INTEGER, text, m -> " " + number(m.group().replace(",", "")) + " ");
        return text.replaceAll("\\s*°\\s*C\\b", " degrees Celsius").replaceAll("\\s*°\\s*F\\b", " degrees Fahrenheit")
                .replaceAll("\\s*°", " degrees").replaceAll("\\s*%", " percent").replace("&", " and ")
                .replace("+", " plus ").replace("=", " equals ").replace("@", " at ")
                // A site name such as python.org, then punctuation that isn't spoken.
                .replaceAll("(?<=[\\p{L}\\d])\\.(?=\\p{Ll}{2})", " dot ").replaceAll(" [—–] |[—–]| ?[()\\[\\]{}]+ ?", ", ")
                .replaceAll("[/_\\\\|~*#<>^`\"“”«»]|(?<!\\p{L})['‘’]|['’](?!\\p{L})|(?<=\\w)-(?=\\w)", " ");
    }

    private static String unit(String unit) {
        switch (unit) {
            case "GB": return "gigabytes";
            case "MB": return "megabytes";
            case "TB": return "terabytes";
            case "KB": return "kilobytes";
            case "GHz": return "gigahertz";
            case "MHz": return "megahertz";
            case "km": return "kilometres";
            case "kg": return "kilograms";
            case "cm": return "centimetres";
            case "mm": return "millimetres";
            case "ms": return "milliseconds";
            default: return "watts";
        }
    }

    private static String replace(Pattern pattern, String text, Function<Matcher, String> spoken) {
        Matcher matcher = pattern.matcher(text);
        StringBuffer out = new StringBuffer();
        while (matcher.find()) matcher.appendReplacement(out, Matcher.quoteReplacement(spoken.apply(matcher)));
        return matcher.appendTail(out).toString();
    }

    private static String number(String digits) {
        // Phone numbers, IDs and codes such as 007 are read digit by digit.
        if (digits.length() > 12 || digits.length() > 1 && digits.startsWith("0")) return digits("." + digits).replaceFirst("^ point ", "");
        return number(Long.parseLong(digits));
    }

    private static String number(long value) {
        if (value < 20) return SMALL[(int) value];
        if (value < 100) return TENS[(int) value / 10] + (value % 10 == 0 ? "" : " " + SMALL[(int) value % 10]);
        long[] sizes = {1_000_000_000, 1_000_000, 1000, 100};
        String[] names = {" billion", " million", " thousand", " hundred"};
        for (int i = 0; i < sizes.length; i++) {
            if (value < sizes[i]) continue;
            long rest = value % sizes[i];
            return number(value / sizes[i]) + names[i] + (rest == 0 ? "" : (rest < 100 ? " and " : " ") + number(rest));
        }
        throw new AssertionError();
    }

    private static String ordinal(String number) {
        int last = number.lastIndexOf(' ') + 1;
        String head = number.substring(0, last), word = number.substring(last);
        switch (word) {
            case "one": return head + "first";
            case "two": return head + "second";
            case "three": return head + "third";
            case "five": return head + "fifth";
            case "eight": return head + "eighth";
            case "nine": return head + "ninth";
            case "twelve": return head + "twelfth";
            default: return head + (word.endsWith("y") ? word.substring(0, word.length() - 1) + "ieth" : word + "th");
        }
    }

    /** ".14.2" as "point fourteen point two"; one decimal part is read digit by digit. */
    private static String digits(String dotted) {
        StringBuilder spoken = new StringBuilder();
        boolean version = dotted.indexOf('.', 1) > 0;
        for (String group : dotted.substring(1).split("\\.")) {
            spoken.append(" point");
            if (version && !group.startsWith("0")) spoken.append(' ').append(number(group));
            else for (char digit : group.toCharArray()) spoken.append(' ').append(SMALL[digit - '0']);
        }
        return spoken.toString();
    }
}
