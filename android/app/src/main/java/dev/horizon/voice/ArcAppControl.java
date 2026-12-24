package dev.horizon.voice;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Arc's commands for its own app: what a tap on a screen does, in words. Plain requests are understood here, without
 * the model. For anything phrased less directly the model may propose a command, which only runs if the user's own
 * message asks for it. Saved keys have no command, so they can't be read out, changed or sent this way.
 */
final class ArcAppControl {
    enum Kind {
        VOICE_START("voice start"), VOICE_END("voice end"), DICTATE("dictate"),
        WAKE_ON("wake on"), WAKE_OFF("wake off"), WAKE_SHOW("wake status"),
        SETTINGS_OPEN("settings open"), SETTINGS_SHOW("settings show"),
        MODEL_SET("model set", 1), MODEL_SHOW("model show"),
        HANDOFFS_ON("handoffs on"), HANDOFFS_OFF("handoffs off"),
        SHARE_LIMITED_ON("sharing limited on"), SHARE_LIMITED_OFF("sharing limited off"),
        SHARE_ALL_ON("sharing all on"), SHARE_ALL_OFF("sharing all off"),
        SLACK_CHANNEL("slack channel", 1), SLACK_HERMES("slack hermes", 1), SLACK_BORIS("slack boris", 1),
        CHANNEL_LIST("channel list"), CHANNEL_CREATE("channel create", 1), CHANNEL_OPEN("channel open", 1),
        CHANNEL_RENAME("channel rename", 2), CHANNEL_TOPIC("channel topic", 2), CHANNEL_DELETE("channel delete", 1),
        COPY("copy last"), HELP("help"),
        // Recognized so Arc can answer them itself. The model can't propose these.
        KEYS(""), STOP("");

        final String command;
        final int values;
        Kind(String command) { this(command, 0); }
        Kind(String command, int values) { this.command = command; this.values = values; }

        /** Deleting a channel can't be undone, and neither can what others in Slack have already read. */
        boolean needsYes() { return this == CHANNEL_DELETE || this == SHARE_LIMITED_ON || this == SHARE_ALL_ON; }
    }

    static final class Action {
        final Kind kind;
        /** The name, ID or model, or empty. For a channel, empty means the one that is open. */
        final String value;
        /** A channel's topic or new name, or empty. */
        final String extra;
        Action(Kind kind, String value, String extra) { this.kind = kind; this.value = value; this.extra = extra; }
        /** The same action as {@link #command} reads it. */
        String text() {
            return (kind.command + ' ' + value).trim() + (extra.isEmpty() ? "" : " | " + extra);
        }
        @Override public String toString() { return text().isEmpty() ? kind.name() : text(); }
    }

    static final String TOOL = "Operate this app (Arc) for the user, only when their message asks for it. One command per call: "
            + "'voice start', 'voice end' (live voice chat, also called a call), 'dictate', 'wake on', 'wake off', 'wake status' (wake word), "
            + "'settings open', 'settings show', 'model set <OpenRouter ID>', 'model show', 'handoffs on', 'handoffs off', "
            + "'channel list', 'channel create <name>', 'channel create <name> | <topic>', 'channel open <name>', "
            + "'channel rename <name> | <new name>', 'channel topic <name> | <topic>', 'channel delete <name>', 'copy last'. "
            + "Take names from the user's message. The app asks the user to confirm a delete. Channels are chats in this app, not in Slack.";

    static final String HELP = "Just tell me, by text or in voice chat. I can start or end a voice chat, turn the wake word on or off, "
            + "create, open, rename or delete channels, open or read out your settings, change my model, "
            + "turn Slack handoffs on or off, and copy my last reply. I'll check with you before I delete anything.";

    static final String NOT_DONE = "I haven't done that. I didn't catch it as a command, so nothing in the app changed. Could you say it again?";

    private static final int MAX_NAME = 40, MAX_TOPIC = 200;
    private static final int I = Pattern.CASE_INSENSITIVE | Pattern.UNICODE_CASE;
    private static final Pattern LEAD = Pattern.compile("^(?:(?:hey|hi|ok|okay|yo|so|and|then|also|now|just|please|arc|"
            + "(?:can|could|would|will) you|i (?:want|need|would like) (?:you )?to|i'd like (?:you )?to|go ahead and|let's|lets|let us|can we)[, ]+)+", I);
    private static final Pattern TRAIL = Pattern.compile("(?:[, ]+(?:please|for me|now|right now|thanks|thank you|again)|, ?arc)+$", I);
    private static final Pattern SPLIT = Pattern.compile("\\s*(?:[;\\n]+|[.!?]\\s+|,?\\s+and then\\s+|,?\\s+then\\s+|,?\\s+and\\s+(?:also\\s+)?|,\\s+)\\s*", I);

    private static final String DET = "(?:(?:the|a|an|my|your|our|this|arc's)\\s+)?(?:new\\s+)?";
    private static final String CALL = "(?:voice (?:chat|call|mode|conversation)|(?:phone )?call)";
    private static final String WAKE = "(?:wake[- ]?(?:word|up word)(?: (?:detection|listening|listener|mode))?|wake listening)";
    private static final String SLACK_ON = "(?:slack )?hand[- ]?offs?|slack delegation";
    private static final String LIMITED = "(?:limited|public|workspace(?:-wide)?) (?:slack )?(?:hand[- ]?offs?|tasks|sharing)";
    private static final String ALL = "(?:all|full|expanded) (?:slack |agent )*(?:hand[- ]?offs?|tasks|sharing)";
    private static final String THIS = "(?:this|the|the current|current|my current)";
    private static final Pattern MODEL_ID = Pattern.compile("[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+");
    // Other apps have channels too.
    private static final Pattern ELSEWHERE = Pattern.compile("\\b(?:slack|discord|telegram|whatsapp|teams|youtube|tv|television|laptop|computer)\\b", I);
    // What follows "and" inside a name when it is really another request.
    private static final Pattern ANOTHER_REQUEST = Pattern.compile("(?:\\band\\b|\\bthen\\b|[,;.!?\\n])\\s*(?:then |also |please |can you |could you )*(?:what|who|when|where|why|how|is|are|do|does|tell|ask|check|look|"
            + "search|find|open|start|turn|switch|create|make|add|delete|remove|rename|show|list|send|move|set|give|explain|go|put|remind)\\b", I);

    private static final Pattern YES = Pattern.compile("(?:yes|yeah|yep|yup|sure|ok|okay|confirm|do it|go ahead|delete (?:it|them)|turn it on)"
            + "(?:[,.! ]+(?:please|do it|go ahead|delete (?:it|them)|turn it on|i'm sure|i am sure|confirm|arc))*");
    private static final Pattern NO = Pattern.compile("(?:no|nope|nah|don't|do not|cancel|stop|never ?mind|keep it|leave it)"
            + "(?:[,.! ]+(?:thanks|thank you|don't|do not|keep it|leave it|cancel|never ?mind|delete it|arc|do it))*");

    private ArcAppControl() { }

    /**
     * The app actions a message asks for, in order, or empty when any part of it is about something else.
     *
     * @param channels the user's channel names, so "go to gym" is understood without the word channel
     */
    static List<Action> parse(String message, List<String> channels) {
        String text = message.trim().replace('’', '\'').replace('‘', '\'').replace('“', '"').replace('”', '"');
        if (text.isEmpty() || text.length() > 400) return Collections.emptyList();
        if (text.startsWith("/")) {
            Action typed = command(text.substring(1));
            return typed == null ? Collections.emptyList() : Collections.singletonList(typed);
        }
        String[] pieces = SPLIT.split(text);
        if (pieces.length > 1) {
            List<Action> actions = new ArrayList<>();
            for (String piece : pieces) {
                if (clean(piece).isEmpty()) continue;
                Action action = one(piece, channels);
                if (action == null) break;
                actions.add(action);
                if (piece == pieces[pieces.length - 1]) return actions;
            }
        }
        // "A channel called food and drink" is one request.
        Action whole = one(text, channels);
        if (whole == null || ANOTHER_REQUEST.matcher(whole.value + "\n" + whole.extra).find()) return Collections.emptyList();
        return Collections.singletonList(whole);
    }

    private static Action one(String piece, List<String> channels) {
        String text = clean(piece);
        if (text.isEmpty()) return null;
        if (matches(text, "(?:start|begin|open|launch|have|do|turn on|switch to|go to|enter|make)(?: up)? " + DET + CALL + "(?: (?:with|to) (?:you|arc|me))?")
                || matches(text, "(?:call|talk to) (?:me|you)(?: (?:out loud|by voice))?|talk(?: out loud| by voice)?")) return of(Kind.VOICE_START);
        if (matches(text, "(?:end|stop|close|leave|exit|finish|turn off) " + DET + CALL + "|hang up(?: the (?:call|phone))?")) return of(Kind.VOICE_END);
        if (matches(text, "(?:start |take )?dictat(?:e|ion|ing)|(?:open|turn on|use) " + DET + "(?:mic|microphone)")) return of(Kind.DICTATE);

        // Speech recognition hears "turn in" for "turn on".
        int wake = toggle(text, WAKE + "|(?:listening|listen) for (?:arc|" + DET + WAKE + "|your name)");
        if (wake != 0) return of(wake > 0 ? Kind.WAKE_ON : Kind.WAKE_OFF);
        if (matches(text, "(?:start )?listen(?:ing)? for (?:arc|your name|" + DET + WAKE + ")")) return of(Kind.WAKE_ON);
        if (matches(text, "is " + DET + WAKE + " (?:on|off|enabled|active|running|working)")) return of(Kind.WAKE_SHOW);

        if (matches(text, "(?:show|read|tell|give|send|get|open|change|set|update|replace|delete|remove|paste|save|use|what(?:'s| is| are))(?: me)?(?: out)? "
                + "(?:the |my |your |our |a |this |new |saved |arc's |open ?router |slack |bot |api )*(?:api key|open ?router key|slack token|bot token|saved keys?|keys|key|token)s?\\b.*")
                && matches(text, ".*\\b(?:my|your|our|saved|open ?router|slack|bot|api|arc's)\\b.*")) return of(Kind.KEYS);
        if (matches(text, "(?:open|show|go to|take me to|bring up|pull up|get to)(?: me)?(?: up)? (?:the |my |your |arc's |app )*settings(?: page| screen| menu)?")) return of(Kind.SETTINGS_OPEN);
        if (matches(text, "(?:what are|what're|list|read|read out|tell me|check|how are) (?:the |my |your |arc's |app |current )*settings(?: set)?")) return of(Kind.SETTINGS_SHOW);

        if (matches(text, "(?:what|which) (?:ai |open ?router )?model (?:are you|do you) (?:using|use|on|running|running on)|what(?:'s| is) (?:the |your |my )(?:current )?(?:ai |open ?router )?model")) return of(Kind.MODEL_SHOW);
        Matcher match = match(text, "(?:set|change|switch) (?:the |your |my )?(?:ai |open ?router )?model to (\\S+)");
        if (match == null) match = match(text, "(?:use|switch to|change to) (?:the )?(?:model )?(" + MODEL_ID.pattern() + ")(?: model)?");
        if (match != null) return new Action(Kind.MODEL_SET, match.group(1), "");

        int limited = toggle(text, LIMITED), all = toggle(text, ALL), handoffs = toggle(text, SLACK_ON);
        if (limited != 0) return of(limited > 0 ? Kind.SHARE_LIMITED_ON : Kind.SHARE_LIMITED_OFF);
        if (all != 0) return of(all > 0 ? Kind.SHARE_ALL_ON : Kind.SHARE_ALL_OFF);
        if (handoffs != 0) return of(handoffs > 0 ? Kind.HANDOFFS_ON : Kind.HANDOFFS_OFF);
        match = match(text, "(?:set|change|update) (?:the |my |your )?(slack channel|hermes|boris)(?:'s)?(?: slack)?(?: member)?(?: id)? to ([A-Za-z0-9]{6,20})");
        if (match != null) {
            String field = match.group(1).toLowerCase(Locale.ROOT), id = match.group(2).toUpperCase(Locale.ROOT);
            return new Action(field.equals("hermes") ? Kind.SLACK_HERMES : field.equals("boris") ? Kind.SLACK_BORIS : Kind.SLACK_CHANNEL, id, "");
        }

        if (matches(text, "copy (?:that|it|this|(?:your|the) (?:last|previous|latest) (?:reply|answer|message|one)|your (?:reply|answer|message))(?: to (?:the |my )?clipboard)?")) return of(Kind.COPY);
        if (matches(text, "what can (?:you|i) (?:do|control|change|say)(?: (?:in|with|to control) (?:the|this|your) app)|(?:show |list )?(?:me )?(?:the |your )?app commands|commands")) return of(Kind.HELP);
        if (stops(text)) return of(Kind.STOP);
        return channel(text, channels);
    }

    private static Action channel(String text, List<String> channels) {
        if (ELSEWHERE.matcher(text).find()) return null;
        if (matches(text, "(?:list|show|see|what are)(?: me)? (?:all )?(?:of )?(?:my |the |your |our )?channels|(?:what|which|how many) channels (?:do (?:i|we|you) have|are there)")) {
            return of(Kind.CHANNEL_LIST);
        }
        String make = "(?:create|make|add|start|open|set up|give me)(?: me)? ";
        Matcher match = match(text, "(?:" + make + "(?:a |another )?(?:new )?|new )channel(?::| (?:called|named|for|about|titled))? (.+?)(?: (?:with (?:the )?topic|about) (.+))?");
        if (match != null) return named(Kind.CHANNEL_CREATE, match.group(1).replaceFirst("(?i)^(?:my|the|all my) ", ""), match.group(2));
        if (matches(text, "(?:" + make + "(?:a |another )(?:new )?|" + make + "new |new )channel")) return of(Kind.CHANNEL_CREATE);
        match = match(text, "(?:create|make|add|start|set up)(?: me)? (?:a |an |another )(?:new )?(.+?) channel");
        if (match != null) return named(Kind.CHANNEL_CREATE, match.group(1), null);

        match = match(text, "rename (.+?) to (.+)");
        if (match == null) match = match(text, "change (?:the )?name of (.+?) to (.+)");
        if (match != null) {
            String from = channelName(match.group(1), channels);
            return from == null ? null : named(Kind.CHANNEL_RENAME, from, match.group(2));
        }
        match = match(text, "(?:set|change|update) (?:the |this )?(?:channel(?:'s)? )?topic(?: (?:of|for|in|on) (.+?))? to (.+)");
        if (match != null) {
            String of = match.group(1) == null ? "" : channelName(match.group(1), channels);
            return of == null ? null : named(Kind.CHANNEL_TOPIC, of, match.group(2));
        }
        match = match(text, "(?:delete|remove|get rid of|trash) (.+)");
        if (match != null) {
            String gone = channelName(match.group(1), channels);
            return gone == null ? null : named(Kind.CHANNEL_DELETE, gone, null);
        }
        match = match(text, "(?:(?:switch|go|move|jump|change|take me|get)(?: me)?(?: back)?(?: over)? to|open|show(?: me)?) (.+)");
        if (match != null) {
            String to = channelName(match.group(1), channels);
            return to == null || to.isEmpty() ? null : named(Kind.CHANNEL_OPEN, to, null);
        }
        return null;
    }

    /** The channel these words name, empty for the open one, or null if they don't say it is a channel. */
    private static String channelName(String words, List<String> channels) {
        String text = words.trim();
        if (matches(text, THIS + " channel|this(?: one)?")) return "";
        Matcher match = match(text, "(?:the |my |our )?(.+?) channel");
        if (match == null) match = match(text, "(?:the |my )?channel (?:called |named )?(.+)");
        if (match != null) return match.group(1);
        String found = find(text, channels);
        return found != null ? found : find(text.replaceFirst("(?i)^(?:the|my) ", ""), channels);
    }

    private static Action named(Kind kind, String value, String extra) {
        String name = unquote(value), more = extra == null ? "" : unquote(extra);
        boolean renames = kind == Kind.CHANNEL_RENAME;
        // The separator and line breaks belong to the command format.
        if (name.length() > MAX_NAME || more.length() > (renames ? MAX_NAME : MAX_TOPIC) || (name + more).matches("(?s).*[|\\n].*")) return null;
        if (name.isEmpty() && kind == Kind.CHANNEL_CREATE || renames && more.isEmpty()) return null;
        return new Action(kind, name, more);
    }

    /** Reads a command as the model or a "/" message writes it, or returns null. */
    static Action command(String input) {
        String text = input.trim().replaceAll("[ \\t]+", " ");
        if (text.isEmpty() || text.length() > 300 || text.indexOf('\n') >= 0) return null;
        for (Kind kind : Kind.values()) {
            if (kind.command.isEmpty() || !text.regionMatches(true, 0, kind.command, 0, kind.command.length())) continue;
            String rest = text.substring(kind.command.length());
            if (!rest.isEmpty() && rest.charAt(0) != ' ') continue;
            rest = rest.trim();
            if (kind.values == 0) {
                if (rest.isEmpty()) return of(kind);
                continue;
            }
            String[] parts = rest.split("\\s*\\|\\s*", -1);
            boolean pair = kind.values == 2 || kind == Kind.CHANNEL_CREATE;
            if (parts.length > (pair ? 2 : 1) || kind.values == 2 && parts.length != 2) return null;
            if (kind.name().startsWith("CHANNEL")) {
                String value = matches(parts[0], THIS + "(?: channel)?") ? "" : parts[0];
                return kind == Kind.CHANNEL_OPEN && value.isEmpty() ? null : named(kind, value, parts.length > 1 ? parts[1] : null);
            }
            return rest.isEmpty() || rest.indexOf(' ') >= 0 ? null : new Action(kind, rest, "");
        }
        return null;
    }

    /** Whether the message is about something this app can do, so the model gets the tool for it. */
    static boolean mentionsApp(String message) {
        return Pattern.compile("\\b(?:channels?|wake[- ]?(?:up )?word|voice (?:chat|call|mode)|call|talk|settings?|model|hand[- ]?offs?|listen(?:ing)?|dictat\\w*|copy|clipboard|this app|the app)\\b", I)
                .matcher(message).find();
    }

    private static final Pattern NOT_NOW = Pattern.compile("\\b(?:don't|dont|do not|never|without|should i|shall i|how (?:do|can|could|would|to)|why|what if|tomorrow|tonight|later|"
            + "(?:at|in|after|before) (?:\\d|noon|midnight)|when(?:ever)?|every(?:day)?|until)\\b", I);

    /**
     * Whether one of the user's messages asks for a command the model proposed. The message must name the thing and the
     * change, and hold every name used, so text from a reply, a lookup or the past can't cause an action.
     */
    static boolean authorized(Action action, List<String> messages) {
        for (String message : messages) if (asksFor(action, message.replace('’', '\''))) return true;
        return false;
    }

    private static boolean asksFor(Action action, String message) {
        String rest = message;
        for (String value : new String[]{action.value, action.extra}) {
            if (value.isEmpty()) continue;
            Matcher found = loosely(value).matcher(rest);
            if (!found.find()) return false;
            rest = rest.substring(0, found.start()) + " _ " + rest.substring(found.end());
        }
        if (NOT_NOW.matcher(rest).find()) return false;
        String on = "on|enable|start|activate|use|allow|want|back", off = "off|disable|stop|deactivate|quit|no more";
        switch (action.kind) {
            case VOICE_START: return has(rest, "voice|call|talk|speak") && has(rest, "start|begin|open|on|have|call|talk|speak|do|want|switch") && !has(rest, off + "|end|hang up");
            case VOICE_END: return has(rest, "voice|call|chat|conversation|hang up|talking") && has(rest, off + "|end|close|leave|hang up|done|finish");
            case DICTATE: return has(rest, "dictat\\w*|mic|microphone");
            case WAKE_ON: return has(rest, "wake|listen|listening") && has(rest, on + "|listen") && !has(rest, off);
            case WAKE_OFF: return has(rest, "wake|listen|listening") && has(rest, off);
            case WAKE_SHOW: return has(rest, "wake|listen|listening|settings?");
            case SETTINGS_OPEN: case SETTINGS_SHOW: return has(rest, "settings?|set ?up|configur\\w*|options|preferences");
            case MODEL_SET: return has(rest, "model|use|switch|change");
            case MODEL_SHOW: return has(rest, "model|settings?");
            case HANDOFFS_ON: return has(rest, "hand[- ]?offs?|slack") && has(rest, on) && !has(rest, off);
            case HANDOFFS_OFF: return has(rest, "hand[- ]?offs?|slack") && has(rest, off);
            case CHANNEL_LIST: return has(rest, "channels?");
            case CHANNEL_CREATE: return !action.value.isEmpty() && has(rest, "channels?") && !ELSEWHERE.matcher(rest).find()
                    && has(rest, "create|make|add|start|new|need|want|set ?up|open|separate");
            case CHANNEL_OPEN: return has(rest, "switch|go|open|move|jump|show|take|back|change");
            case CHANNEL_RENAME: return has(rest, "rename|call|name|change");
            case CHANNEL_TOPIC: return has(rest, "topic|description|about");
            case CHANNEL_DELETE: return has(rest, "channels?") && has(rest, "delete|remove|get rid|trash|clear out|drop");
            case COPY: return has(rest, "copy|clipboard");
            case HELP: return true;
            // Who can read Arc's Slack tasks is changed only by asking for it outright.
            default: return false;
        }
    }

    private static final Pattern CLAIM = Pattern.compile("\\bI(?:'ve|'ll|'m| have| will| am)?(?: just| now| already)* (?:"
            + "end|start|creat|ma[dk]e|making|open|switch|mov|renam|delet|remov|turn|chang|set|hung|hang|stop|clos|copy|copi)\\w*\\b[^.!?\\n]*", I);

    /** Whether a reply says Arc did, or is about to do, something in this app. */
    static boolean claimsAction(String reply) {
        Matcher claim = CLAIM.matcher(reply.replace('’', '\''));
        while (claim.find()) {
            if (has(claim.group(), "channels?|calls?|voice chat|chat|conversation|wake word|settings?|model|hand[- ]?offs?|clipboard|listening")
                    || matches(claim.group(), "I(?:'ve| have)?(?: just| now)* stopped")) return true;
        }
        return false;
    }

    private static boolean has(String text, String words) { return Pattern.compile("\\b(?:" + words + ")\\b", I).matcher(text).find(); }

    /** Matches a name as said or typed: any case, and spaces, dashes and underscores alike. */
    private static Pattern loosely(String value) {
        List<String> words = new ArrayList<>();
        for (String word : value.trim().split("[\\s_-]+")) if (!word.isEmpty()) words.add(Pattern.quote(word));
        return Pattern.compile("(?<![\\p{L}\\p{N}])" + String.join("[\\s_-]*", words) + "(?![\\p{L}\\p{N}])", I);
    }

    /** The name in the list the user means, or null. */
    static String find(String name, List<String> names) {
        String key = key(name);
        if (key.isEmpty()) return null;
        for (String candidate : names) if (key(candidate).equals(key)) return candidate;
        return null;
    }

    private static String key(String name) { return unquote(name).toLowerCase(Locale.ROOT).replaceAll("[\\s_'-]+", "").replaceFirst("^#", ""); }

    static boolean validModel(String model) { return MODEL_ID.matcher(model).matches(); }

    /** What Arc asks before a step that can't be taken back. */
    static String question(Action action, String channel) {
        switch (action.kind) {
            case CHANNEL_DELETE: return "Delete " + channel + " and everything in it? I can't bring it back.";
            case SHARE_LIMITED_ON: return "Let me post limited tasks in your Slack channel? Everyone in the workspace could read them.";
            case SHARE_ALL_ON: return "Let me post every kind of agent task in your Slack channel, including questions about your email and calendar? Everyone in it can read the requests and replies.";
            default: throw new IllegalArgumentException("No question for " + action.kind);
        }
    }

    static boolean yes(String text) { return YES.matcher(answer(text)).matches(); }
    static boolean no(String text) { return NO.matcher(answer(text)).matches(); }

    private static String answer(String text) {
        return text.trim().toLowerCase(Locale.ROOT).replace('’', '\'').replaceAll("[.!? ]+$", "").replaceAll("\\s+", " ");
    }

    /** Asks to stop what Arc is doing, and nothing else, so "stop the music" is still a request. */
    static boolean stops(String text) {
        return matches(clean(text.replace('’', '\'')), "(?:stop|cancel)(?: (?:it|that|this|working|what you're doing))?");
    }

    /** 1 when the text turns this on, -1 when it turns it off, else 0. */
    private static int toggle(String text, String thing) {
        String what = DET + "(?:" + thing + ")";
        if (matches(text, "(?:turn|switch|put)(?: back)? (?:on|in) " + what + "|(?:turn|switch|put) " + what + " (?:back )?on|(?:enable|activate|start|allow|use) " + what)) return 1;
        if (matches(text, "(?:turn|switch) off " + what + "|(?:turn|switch) " + what + " off|(?:disable|deactivate|stop) " + what)) return -1;
        return 0;
    }

    private static Action of(Kind kind) { return new Action(kind, "", ""); }

    private static boolean matches(String text, String pattern) { return match(text, pattern) != null; }

    private static Matcher match(String text, String pattern) {
        Matcher matcher = Pattern.compile("(?:" + pattern + ")", I).matcher(text);
        return matcher.matches() ? matcher : null;
    }

    private static String clean(String text) {
        String bare = text.trim().replaceAll("\\s+", " ").replaceFirst("[.!?, ]+$", "");
        bare = LEAD.matcher(bare).replaceFirst("");
        return TRAIL.matcher(bare).replaceFirst("").trim();
    }

    private static String unquote(String text) {
        return text.trim().replaceAll("^[\"'#]+|[\"'.!?,]+$", "").trim();
    }

    /** One command per line, for keeping what waits for a yes. */
    static String write(List<Action> actions) {
        List<String> lines = new ArrayList<>();
        for (Action action : actions) lines.add(action.text());
        return String.join("\n", lines);
    }

    static List<Action> read(String saved) {
        List<Action> actions = new ArrayList<>();
        for (String line : Arrays.asList(saved.split("\n"))) {
            Action action = command(line);
            if (action != null) actions.add(action);
        }
        return actions;
    }
}
