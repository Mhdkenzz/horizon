package dev.horizon.voice;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.EnumSet;
import java.util.List;

import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** Several messages in a row share one reply, without loosening what any of them authorizes. */
public final class ArcInboxTest {
    public static void main(String[] args) {
        aThoughtSplitOverMessagesSharesOneReply();
        commandsApprovalsAndPrivateRequestsStayAlone();
        laterMessagesCountBeforeAnythingIsSaidOrDone();
        actionsNeedOneWholeMessage();
        theFinishedReplyReplacesItsWorkings();
        suggestionsAreShortAndPlain();
        aReplyStaysInOneChannel();
        System.out.println("Arc inbox tests passed");
    }

    private static void aThoughtSplitOverMessagesSharesOneReply() {
        // The messages from the example this was modelled on.
        equal(List.of("ask Hermes what my laptop temp", "And what's being used", "Also ask Boris the weather", "Also is Claude code running anything"),
                joining(List.of(), "ask Hermes what my laptop temp", "And what's being used", "Also ask Boris the weather",
                        "Also is Claude code running anything"), "one reply for all four");
        equal(List.of("what about the older one"), joining(List.of("best 1B model?"), "what about the older one"), "join a turn under way");
        check(ArcHarness.liveLaptopRequest("ask Hermes what my laptop temp"), "temp means temperature");
        List<ArcInbox.Item> saved = ArcInbox.joining(items("best 1B model?"), items("and is my laptop hot"), text -> false, true);
        check(saved.isEmpty(), "a live laptop reading can't join a turn that model history already holds");
    }

    private static void aReplyStaysInOneChannel() {
        List<ArcInbox.Item> waiting = List.of(new ArcInbox.Item("and the tyres?", 1, 1), new ArcInbox.Item("best oven temperature for bread", 2, 2),
                new ArcInbox.Item("and the rims?", 3, 1));
        equal(List.of("and the tyres?"), ArcInbox.texts(ArcInbox.joining(items("what motor fits?"), waiting, text -> false, false)),
                "stop at another channel's message");
        List<ArcInbox.Item> next = ArcInbox.joining(List.of(), waiting.subList(1, 3), text -> false, false);
        equal(List.of("best oven temperature for bread"), ArcInbox.texts(next), "the other channel gets its own turn");
    }

    private static void commandsApprovalsAndPrivateRequestsStayAlone() {
        for (String alone : List.of("Yes, ask Hermes", "yes", "show arc failures", "reset arc learning", "check my email", "focus setup")) {
            equal(List.of("best 1B model?"), joining(List.of(), "best 1B model?", alone, "thanks"), "stop before: " + alone);
            equal(List.of(alone), joining(List.of(), alone, "best 1B model?"), "answer alone: " + alone);
            equal(List.of(), joining(List.of(alone), "best 1B model?"), "nothing joins: " + alone);
        }
        equal("latest python release", ArcInbox.research(List.of("what's my laptop at", "temperature wise", "latest python release")),
                "nor when the laptop question itself is split");
        check(ArcHarness.privateRequest("what are my\nappointments"), "splitting a private request over messages doesn't hide it");
        equal("latest python release", ArcInbox.research(List.of("is my laptop hot", "latest python release")),
                "a laptop question doesn't switch off the checks on research beside it");
    }

    private static void laterMessagesCountBeforeAnythingIsSaidOrDone() {
        List<List<String>> waiting = new ArrayList<>(List.of(List.of("actually don't"), List.of(), List.of("and hi")));
        List<String> heard = new ArrayList<>();
        List<String> ran = new ArrayList<>();
        String reply = ArcHarness.run(List.of("Open Calculator on my laptop"), EnumSet.of(ArcHarness.Tool.HERMES_REQUEST),
                new ArcHarness.Planner() {
                    @Override public void heard(List<String> messages) { heard.addAll(messages); }
                    @Override public ArcHarness.Step decide(List<ArcHarness.Result> results) {
                        return heard.isEmpty() ? ArcHarness.Step.call(new ArcHarness.Call("1", "hermes_request", "Open Calculator on my laptop"))
                                : heard.contains("actually don't") ? ArcHarness.Step.answer("Okay, leaving it.") : null;
                    }
                }, (tool, input) -> { ran.add(input); return Update.of(State.COMPLETED, "Opened"); }, () -> false, result -> { },
                () -> waiting.isEmpty() ? Collections.emptyList() : waiting.remove(0));
        equal("Okay, leaving it.", reply, "answer what was said last");
        check(ran.isEmpty(), "a step decided before the user changed their mind must not run");
        int[] rounds = {0};
        ArcHarness.run(List.of("hi there"), EnumSet.noneOf(ArcHarness.Tool.class), results -> ArcHarness.Step.answer("Hey"),
                (tool, input) -> null, () -> false, result -> { }, () -> { rounds[0]++; return List.of("more"); });
        equal(6, rounds[0], "someone who never stops typing still gets a reply");
    }

    private static void actionsNeedOneWholeMessage() {
        equal(List.of("Open Calculator on my laptop"), runs("Open Calculator on my laptop", "Open Calculator on my laptop", "what's a good name for a cat"),
                "an unrelated message doesn't block an action");
        equal(List.of(), runs("Open Calculator on my laptop", "Open Calculator", "on my laptop is where I work"),
                "words from two messages never add up to an action");
        equal(List.of(), runs("Open Calculator on my laptop", "Don't Open Calculator on my laptop", "ok"), "a refusal isn't an action");
    }

    private static List<String> runs(String request, String... messages) {
        List<String> ran = new ArrayList<>();
        ArcHarness.run(Arrays.asList(messages), EnumSet.of(ArcHarness.Tool.HERMES_REQUEST), results -> results.isEmpty()
                        ? ArcHarness.Step.call(new ArcHarness.Call("1", "hermes_request", request)) : ArcHarness.Step.answer("ok"),
                (tool, input) -> { ran.add(input); return Update.of(State.COMPLETED, "Opened"); }, () -> false, result -> { }, Collections::emptyList);
        return ran;
    }

    private static void theFinishedReplyReplacesItsWorkings() {
        ArcOrchestrator.Job lookup = new ArcOrchestrator.Job(ArcOrchestrator.Capability.CLOUD_LOOKUP, "Look up latest python", true);
        Update found = Update.of(State.COMPLETED, "Python 3.15.3 is out. <https://www.python.org/downloads/|python.org>");
        List<ArcDelivery.Shown> shown = List.of(ArcDelivery.immediate(lookup, found, true, false));
        equal("Boris says (not checked yet): " + found.detail, shown.get(0).message, "a lone lookup needn't say what it answers");
        String good = "It's 3.15.3, out on [python.org](https://www.python.org/downloads).";
        check(ArcDelivery.standsAlone(good, shown), "a full answer with its source replaces the raw result");
        check(ArcDelivery.standsAlone(ArcDelivery.NOT_CHECKED_NOTE + "\n\n" + good, shown), "so does one with a caveat");
        for (String weak : List.of("", "It's 3.15.3.", ArcDelivery.NOT_CHECKED_NOTE, "See https://www.python.org/downloads above.")) {
            check(!ArcDelivery.standsAlone(weak, shown), "keep the result beside: " + weak);
        }
        check(!ArcDelivery.standsAlone(good, List.of()), "nothing to replace");
        check(!ArcDelivery.standsAlone("Done. [python.org](https://www.python.org/downloads)", shown), "a link alone doesn't carry the answer");
        ArcOrchestrator.Job health = new ArcOrchestrator.Job(ArcOrchestrator.Capability.LAPTOP_HEALTH, "laptop temp");
        List<ArcDelivery.Shown> temp = List.of(ArcDelivery.immediate(health,
                Update.of(State.COMPLETED, "The laptop's on and reachable. The CPU is at 61.0 °C."), false, false));
        check(ArcDelivery.standsAlone("Your laptop's at 61°C, so it's fine.", temp), "the reading is still there");
        check(!ArcDelivery.standsAlone("Done.", temp), "the reading would be lost");
        String old = "Boris replied (not yet source-checked): (latest python) " + "word ".repeat(400);
        check(ArcDelivery.clipKeepingLabel(old, 1200, "…").startsWith("Boris replied (not yet source-checked): (latest python) …"),
                "chats saved by earlier versions keep their labels");
    }

    private static void suggestionsAreShortAndPlain() {
        String answer = "It's 61 degrees.\n\n>> Check it again";
        equal("Check it again", ArcDelivery.suggestionIn(answer), "take the follow-up");
        equal("It's 61 degrees.", ArcDelivery.withoutSuggestion(answer), "and leave it out of the reply");
        for (String bad : List.of("Hi", "Hi\n>> see https://x.co/a", "Hi\n>> " + "long ".repeat(10), "Hi\n>> check my email", "a >> b")) {
            equal("", ArcDelivery.suggestionIn(bad), "no button for: " + bad);
        }
        equal("a >> b", ArcDelivery.withoutSuggestion("a >> b"), "leave ordinary text alone");
        equal("Go for a walk.", ArcDelivery.withoutSuggestion("Go for a walk. >> What's your vibe right now"), "even on the same line");
        equal("", ArcDelivery.suggestionIn("Go for a walk. >> What's your vibe right now"), "Arc's own question isn't something the user would send");
        equal("Can you check again", ArcDelivery.suggestionIn("It's 61.\n>> Can you check again"), "a request to Arc is");
        equal("It's 48.", ArcDelivery.withoutOffer("It's 48. Let me know if you need anything else."), "drop a stock offer of help");
        for (String keep : List.of("Let me know which laptop you mean.", "Ask your boss. They'll let me know.")) {
            equal(keep, ArcDelivery.withoutOffer(keep), "keep: " + keep);
        }
    }

    private static List<String> joining(List<String> answering, String... waiting) {
        return ArcInbox.texts(ArcInbox.joining(items(answering.toArray(new String[0])), items(waiting), "focus setup"::equals, false));
    }

    private static List<ArcInbox.Item> items(String... texts) {
        List<ArcInbox.Item> items = new ArrayList<>();
        for (String text : texts) items.add(new ArcInbox.Item(text, items.size(), 1));
        return items;
    }

    private static void equal(Object expected, Object actual, String message) {
        check(expected.equals(actual), message + "\n  expected: " + expected + "\n  actual:   " + actual);
    }

    private static void check(boolean condition, String message) { if (!condition) throw new AssertionError(message); }
}
