package dev.horizon.voice;

public final class ArcReplyFormatTest {
    public static void main(String[] args) {
        rendersChatMarkup();
        stacksTableRowsForPhoneWidth();
        keepsUnsafeLinksInertAndCodeLiteral();
        System.out.println("Arc reply formatting tests passed");
    }

    private static void rendersChatMarkup() {
        var reply = ArcReplyFormat.parse("## Usage\n- **30% used**\n- *70% left*\n\n[Reset guide](https://example.com/reset)");
        check("Usage\n• 30% used\n• 70% left\n\nReset guide".equals(reply.text), "render readable text without Markdown markers");
        check(reply.styles.stream().anyMatch(s -> "bold".equals(s.kind) && "30% used".equals(reply.text.substring(s.start, s.end))), "render bold");
        check(reply.styles.stream().anyMatch(s -> "italic".equals(s.kind) && "70% left".equals(reply.text.substring(s.start, s.end))), "render italics");
        check(reply.styles.stream().anyMatch(s -> "https://example.com/reset".equals(s.url)
                && "Reset guide".equals(reply.text.substring(s.start, s.end))), "retain the target on the source label");
    }

    private static void stacksTableRowsForPhoneWidth() {
        var reply = ArcReplyFormat.parse("| Warning | Used | Left |\n|---|---|---|\n| **Plus** | 50% | 50% |\n| Standard | 75% | 25% |");
        check("• Plus: Used: 50% · Left: 50%\n• Standard: Used: 75% · Left: 25%".equals(reply.text), "turn pipe tables into readable rows");
    }

    private static void keepsUnsafeLinksInertAndCodeLiteral() {
        var reply = ArcReplyFormat.parse("[App](intent://open) and [Bad](https://alice@example.com)\n\n```sh\necho '**hi**'\n```\nUse `--flag`.");
        check("App and Bad\n\necho '**hi**'\nUse --flag.".equals(reply.text), "hide unsafe link targets and keep code contents literal");
        check(reply.styles.stream().noneMatch(s -> s.url != null), "do not create unsafe links");
        check(reply.styles.stream().anyMatch(s -> "code".equals(s.kind) && "--flag".equals(reply.text.substring(s.start, s.end))), "render inline code");
        check(ArcReplyFormat.parse("2 * 3 = 6\n-3 degrees\n<plain>").text.equals("2 * 3 = 6\n-3 degrees\n<plain>"), "preserve ordinary text");
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
