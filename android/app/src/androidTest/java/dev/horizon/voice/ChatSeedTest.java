package dev.horizon.voice;

import android.test.InstrumentationTestCase;

/** Seeds a rendered-reply sample on a disposable emulator; contains no personal data. */
public final class ChatSeedTest extends InstrumentationTestCase {
    public void testSeedFormattedReply() throws Exception {
        StringBuilder reply = new StringBuilder("## Sample heading\n\nSome **bold** and *italic* text with `inline code`.\n\n"
                + "- First item\n- Second item\n\n1. Step one\n2. Step two\n\n```\nprint(\"hello\")\n```\n\n"
                + "See the [Example site](https://example.com/docs) for more.\n\n");
        for (int i = 1; i <= 40; i++) reply.append("Paragraph ").append(i).append(" keeps the reply long enough to scroll.\n\n");
        reply.append("END OF REPLY");
        try (ChatMemoryStore memory = new ChatMemoryStore(getInstrumentation().getTargetContext())) {
            long now = System.currentTimeMillis();
            memory.completeTurn(memory.beginTurn("Show a formatted sample", "openrouter", now), reply.toString(), now + 1);
        }
    }
}
