package dev.horizon.voice;

public final class ArcReplyFormatTest {
    public static void main(String[] args) {
        rendersChatMarkup();
        stacksTableRowsForPhoneWidth();
        keepsUnsafeLinksInertAndCodeLiteral();
        rendersSlackLinks();
        decodesSlackEntitiesOnceWithoutCreatingLinks();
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

    private static void rendersSlackLinks() {
        var reply = ArcReplyFormat.parse("Released December 8, 2026. <https://www.python.org/downloads/release/python-3153/|Official Python release page>");
        check("Released December 8, 2026. Official Python release page".equals(reply.text), "render a Slack link as its label");
        check(reply.styles.stream().anyMatch(s -> "https://www.python.org/downloads/release/python-3153/".equals(s.url)
                && "Official Python release page".equals(reply.text.substring(s.start, s.end))), "link the Slack label to its target");
        var bare = ArcReplyFormat.parse("See <https://example.com/a>.");
        check("See https://example.com/a.".equals(bare.text), "render an unlabelled Slack link as its address");
        check(bare.styles.stream().anyMatch(s -> "https://example.com/a".equals(s.url)), "link an unlabelled Slack link");
        check("Docs".equals(ArcDelivery.speakable("<https://example.com/docs|Docs>")), "speech reads the label, not the address");
        var unsafe = ArcReplyFormat.parse("<https://alice@example.com|Sign in>");
        check("Sign in".equals(unsafe.text) && unsafe.styles.stream().noneMatch(s -> s.url != null), "keep unsafe Slack links inert");
        check("<plain> and <b>".equals(ArcReplyFormat.parse("<plain> and <b>").text), "leave other angle brackets alone");
    }

    private static void decodesSlackEntitiesOnceWithoutCreatingLinks() {
        String wire = "AT&amp;T &lt;5 &gt;3 &amp;lt; &amp;gt; &amp;amp;\n"
                + "<https://example.com/?a=1&amp;b=2|AT&amp;T &lt;Docs&gt;>\n"
                + "[Report](https://example.com/report?a=1&amp;b=2)\n"
                + "https://example.com/plain?a=1&amp;b=2\n"
                + "&lt;https://example.com/?a=1&amp;b=2|not a link&gt;\n&lt;https://example.com/&gt;\n"
                + "<https://example.com/also-literal&gt;\n"
                + "```\ncode &amp; &lt; &gt;\n```";
        String peer = "U12345678", root = "1234.001";
        ArcOrchestrator.Job lookup = new ArcOrchestrator.Job(ArcOrchestrator.Capability.CLOUD_LOOKUP, "Look up AT&T", true);
        var result = new SlackTaskSession(() -> 0, ms -> { throw new AssertionError(); })
                .waitForReply(peer, root, lookup.id, 30_000,
                        () -> java.util.List.of(new SlackTaskSession.Reply(peer, root, "1234.002", "ARC_RESULT " + lookup.id + "\n" + wire)),
                        body -> new ArcOrchestrator.Update(ArcOrchestrator.State.COMPLETED, root, body), update -> {}, () -> false, lookup);
        check(result.detail.startsWith("AT&T"), "Ordinary Slack ampersands are decoded in the reply text");
        var reply = ArcReplyFormat.parse(ArcDelivery.immediate(lookup, result, false).message);
        check(reply.text.equals("Boris replied: (AT&T)\nAT&T <5 >3 &lt; &gt; &amp;\nAT&T <Docs>\nReport\n"
                + "https://example.com/plain?a=1&b=2\n"
                + "<https://example.com/?a=1&b=2|not a link>\n<https://example.com/>\n<https://example.com/also-literal>\ncode & < >"),
                "Display exactly one layer of Slack escapes, including labels, literal angles and code");
        var links = reply.styles.stream().filter(s -> s.url != null).toList();
        check(links.size() == 3 && "https://example.com/?a=1&b=2".equals(links.get(0).url)
                && "AT&T <Docs>".equals(reply.text.substring(links.get(0).start, links.get(0).end))
                && "https://example.com/report?a=1&b=2".equals(links.get(1).url)
                && "https://example.com/plain?a=1&b=2".equals(links.get(2).url),
                "Actual links stay clickable, with their full decoded targets; escaped link markup stays literal");
        check(ArcReplyFormat.parse("Example: `&lt;tag&gt;`\n```\n&amp;\n```").text.equals("Example: &lt;tag&gt;\n&amp;"),
                "Non-Slack code stays literal");
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
