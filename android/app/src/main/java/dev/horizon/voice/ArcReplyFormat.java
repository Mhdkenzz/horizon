package dev.horizon.voice;

import java.net.URI;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Renders the small Markdown subset used in chat, without HTML or a WebView. */
final class ArcReplyFormat {
    private static final Pattern HEADING = Pattern.compile("^\\s{0,3}#{1,6}\\s+(.+)$");
    private static final Pattern BULLET = Pattern.compile("^\\s*[-+*]\\s+");
    private static final Pattern FENCE = Pattern.compile("^\\s*(`{3,}|~{3,})(.*)$");
    private static final String INLINE_MARKUP =
            "\\\\([\\\\`*_\\[\\]])|(`++)([^`]++)\\2|\\[([^\\[\\]]++)\\]\\(([^\\s()]++(?:\\([^\\s()]*+\\)[^\\s()]*+)?+)\\)"
            + "|\\*\\*([^*\\s](?:[^*]*?[^*\\s])?)\\*\\*|(?<!\\*)\\*([^*\\s](?:[^*]*?[^*\\s])?)\\*(?!\\*)"
            // Slack's own link syntax, <https://example.com|label> or <https://example.com>, as agents' Slack replies use it.
            + "|<(https?://[^\\s|<>]+)(?:\\|([^<>\\n]+))?>";
    private static final Pattern INLINE = Pattern.compile(INLINE_MARKUP + "|\\bhttps?://[^\\s<>\\[\\]`]+", Pattern.CASE_INSENSITIVE);
    private static final Pattern SLACK_INLINE = Pattern.compile(INLINE_MARKUP
            + "|(?<!<)(?<!&lt;)(?<!&amp;lt;)\\bhttps?://(?:(?!&(?:lt|gt);)[^\\s<>\\[\\]`])++", Pattern.CASE_INSENSITIVE);

    static final class Style {
        final String kind, url;
        final int start, end;
        Style(String kind, String url, int start, int end) {
            this.kind = kind;
            this.url = url;
            this.start = start;
            this.end = end;
        }
    }

    final String text;
    final List<Style> styles;

    private ArcReplyFormat(String text, List<Style> styles) {
        this.text = text;
        this.styles = Collections.unmodifiableList(styles);
    }

    static ArcReplyFormat parse(String source) {
        StringBuilder text = new StringBuilder(source.length());
        List<Style> styles = new ArrayList<>();
        boolean slack = ArcDelivery.isAgentReply(source);
        String[] lines = source.split("\\r\\n|\\n|\\r", -1);
        String fence = "";
        boolean hasLine = false;
        for (int i = 0; i < lines.length; i++) {
            String line = lines[i];
            Matcher marker = FENCE.matcher(line);
            if (marker.matches()) {
                if (fence.isEmpty()) {
                    fence = marker.group(1);
                    continue;
                }
                if (marker.group(1).startsWith(fence) && marker.group(2).trim().isEmpty()) {
                    fence = "";
                    continue;
                }
            }
            String[] headers = fence.isEmpty() && i + 1 < lines.length ? cells(line) : new String[0];
            if (headers.length > 1 && separator(cells(lines[i + 1]), headers.length)
                    && i + 2 < lines.length && cells(lines[i + 2]).length == headers.length) {
                i += 2;
                while (i < lines.length) {
                    String[] row = cells(lines[i]);
                    if (row.length != headers.length) break;
                    if (hasLine) text.append('\n');
                    hasLine = true;
                    text.append("• ");
                    boolean hasCell = !row[0].isEmpty();
                    appendInline(row[0], text, styles, slack);
                    for (int j = 1; j < row.length; j++) {
                        if (row[j].isEmpty()) continue;
                        if (hasCell) text.append(j == 1 && !row[0].isEmpty() ? ": " : " · ");
                        if (!headers[j].isEmpty()) appendInline(headers[j] + ": ", text, styles, slack);
                        appendInline(row[j], text, styles, slack);
                        hasCell = true;
                    }
                    i++;
                }
                i--;
                continue;
            }
            if (hasLine) text.append('\n');
            hasLine = true;
            int start = text.length();
            if (!fence.isEmpty()) {
                text.append(decoded(line, slack));
                style(styles, "code", null, start, text.length());
            } else {
                Matcher heading = HEADING.matcher(line);
                if (heading.matches()) {
                    appendInline(heading.group(1), text, styles, slack);
                    style(styles, "bold", null, start, text.length());
                } else {
                    appendInline(BULLET.matcher(line).replaceFirst("• "), text, styles, slack);
                }
            }
        }
        return new ArcReplyFormat(text.toString(), styles);
    }

    private static String[] cells(String raw) {
        String line = raw.trim();
        if (!line.contains("|")) return new String[0];
        if (line.startsWith("|")) line = line.substring(1);
        if (line.endsWith("|")) line = line.substring(0, line.length() - 1);
        String[] cells = line.split("(?<!\\\\)\\|", -1);
        for (int i = 0; i < cells.length; i++) cells[i] = cells[i].trim().replace("\\|", "|");
        return cells;
    }

    private static boolean separator(String[] cells, int columns) {
        if (cells.length != columns) return false;
        for (String cell : cells) if (!cell.matches(":?-{3,}:?")) return false;
        return true;
    }

    private static void appendInline(String line, StringBuilder text, List<Style> styles, boolean slack) {
        Matcher tokens = (slack ? SLACK_INLINE : INLINE).matcher(line);
        int cursor = 0;
        while (tokens.find()) {
            text.append(decoded(line.substring(cursor, tokens.start()), slack));
            int start = text.length();
            if (tokens.group(1) != null) {
                text.append(tokens.group(1));
            } else if (tokens.group(3) != null) {
                text.append(decoded(tokens.group(3), slack));
                style(styles, "code", null, start, text.length());
            } else if (tokens.group(4) != null) {
                text.append(decoded(tokens.group(4), slack));
                String url = decoded(tokens.group(5), slack);
                if (webLink(url)) style(styles, "link", url, start, text.length());
            } else if (tokens.group(6) != null || tokens.group(7) != null) {
                boolean bold = tokens.group(6) != null;
                text.append(decoded(tokens.group(bold ? 6 : 7), slack));
                style(styles, bold ? "bold" : "italic", null, start, text.length());
            } else if (tokens.group(8) != null) {
                String url = decodeSlackEntities(tokens.group(8));
                String label = tokens.group(9) == null ? url : decodeSlackEntities(tokens.group(9)).trim();
                if (label.isEmpty()) label = url;
                text.append(label);
                if (webLink(url)) style(styles, "link", url, start, text.length());
            } else {
                String raw = decoded(tokens.group(), slack);
                String url = raw.replaceFirst("[.,;:!?)}]+$", "");
                text.append(raw);
                if (webLink(url)) style(styles, "link", url, start, start + url.length());
            }
            cursor = tokens.end();
        }
        text.append(decoded(line.substring(cursor), slack));
    }

    private static String decoded(String text, boolean slack) {
        return slack ? decodeSlackEntities(text) : text;
    }

    // Entity text is decoded only after tokenizing the markup, so escaped angles cannot delimit a link.
    static String decodeSlackEntities(String text) {
        return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&");
    }

    private static boolean webLink(String value) {
        try {
            URI url = URI.create(value);
            return ("https".equalsIgnoreCase(url.getScheme()) || "http".equalsIgnoreCase(url.getScheme()))
                    && url.getHost() != null && url.getRawUserInfo() == null;
        } catch (IllegalArgumentException invalid) {
            return false;
        }
    }

    private static void style(List<Style> styles, String kind, String url, int start, int end) {
        if (start < end) styles.add(new Style(kind, url, start, end));
    }
}
