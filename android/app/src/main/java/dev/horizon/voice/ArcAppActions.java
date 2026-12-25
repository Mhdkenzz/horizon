package dev.horizon.voice;

import android.Manifest;
import android.app.NotificationManager;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;

import java.util.ArrayList;
import java.util.Collections;
import java.util.EnumSet;
import java.util.List;
import java.util.Set;

import static dev.horizon.voice.ArcAppControl.Action;
import static dev.horizon.voice.ArcAppControl.Kind;
import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** Carries out {@link ArcAppControl} commands during a turn. Worker thread, except where noted. */
final class ArcAppActions {
    /** What only the screen can do. It happens once the turn is over, because voice chat can't start before that. */
    enum Screen { WAKE_PERMISSIONS, END_VOICE, SETTINGS, DICTATE, VOICE }

    /** Someone who left Arc before this happened no longer expects the microphone to open. */
    private static final long SCREEN_MS = 60_000;
    private static final Set<Screen> waiting = EnumSet.noneOf(Screen.class);
    private static long askedAt;
    // The channel the user deleted from inside it. It goes when Arc has finished answering there.
    private static volatile long leftChannel;

    private final Context context;
    private final SharedPreferences settings;
    private final ChatMemoryStore memory;
    private final long channel;
    private final boolean voiceChat;
    private boolean acted;
    private boolean used;
    private final List<Action> unconfirmed = new ArrayList<>();
    private final List<String> questions = new ArrayList<>();

    /** @param channel where the message was sent, which is what "this channel" means */
    ArcAppActions(Context context, ChatMemoryStore memory, long channel, boolean voiceChat) {
        this.context = context;
        this.settings = context.getSharedPreferences("settings", Context.MODE_PRIVATE);
        this.memory = memory;
        this.channel = channel;
        this.voiceChat = voiceChat;
    }

    static List<String> channelNames(Context context) {
        List<String> names = new ArrayList<>();
        for (ArcChannels.Channel channel : ArcChannels.all(context)) names.add(channel.name);
        return names;
    }

    /** Takes what the screen should do now, in order. Voice chat comes last, over anything else that opened. */
    static synchronized List<Screen> takeScreens() {
        if (waiting.isEmpty()) return Collections.emptyList();
        List<Screen> now = SystemClock.elapsedRealtime() - askedAt < SCREEN_MS ? new ArrayList<>(waiting) : Collections.emptyList();
        waiting.clear();
        return now;
    }

    private static synchronized void show(Screen screen) {
        waiting.add(screen);
        askedAt = SystemClock.elapsedRealtime();
    }

    /** Main thread, once no turn is active. Returns whether there was a channel to delete. */
    static boolean deleteLeftChannel(Context context) {
        long id = leftChannel;
        leftChannel = 0;
        if (id == 0) return false;
        try { ArcChannels.delete(context, id); }
        catch (IllegalArgumentException alreadyGone) { /* Deleted from the drawer meanwhile. */ }
        return true;
    }

    private ArcChannels.Channel named(String name) {
        if (name.isEmpty()) return ArcChannels.byId(ArcChannels.all(context), channel);
        ArcChannels.Channel found = ArcChannels.find(context, name);
        return found == null && name.matches("(?i)main|default|home") ? ArcChannels.byId(ArcChannels.all(context), ArcChannels.MAIN) : found;
    }

    /** Whether this turn changed something in Arc, which the user saw happen. */
    boolean acted() { return acted; }

    /** Whether this turn ran, tried or asked about any app action, so the reply has a real outcome to report. */
    boolean used() { return used; }

    /** Actions that wait for a yes, to keep until the user's next message. */
    List<Action> unconfirmed() { return unconfirmed; }

    String questions() { return String.join(" ", questions); }

    /** Runs what the user asked for, stopping to ask before anything that can't be undone. */
    String run(List<Action> actions) {
        List<String> said = new ArrayList<>();
        for (Action action : actions) {
            Update result = run(action, false);
            if (result.cause != Cause.CLARIFICATION) said.add(result.detail);
        }
        if (!questions.isEmpty()) said.add(questions());
        return String.join(" ", said);
    }

    /** Runs what the user has just said yes to. */
    String runConfirmed(List<Action> actions) {
        List<String> said = new ArrayList<>();
        for (Action action : actions) said.add(run(action, true).detail);
        return String.join(" ", said);
    }

    Update run(Action action, boolean confirmed) {
        used = true;
        try {
            ArcChannels.Channel channel = null;
            if (action.kind == Kind.CHANNEL_OPEN || action.kind == Kind.CHANNEL_RENAME || action.kind == Kind.CHANNEL_TOPIC || action.kind == Kind.CHANNEL_DELETE) {
                channel = named(action.value);
                if (channel == null) return blocked("I can't find a channel called " + action.value + ".");
            }
            if (action.kind == Kind.CHANNEL_DELETE && channel.id == ArcChannels.MAIN) return blocked("That's your main channel, so it has to stay.");
            if ((action.kind == Kind.SHARE_LIMITED_ON || action.kind == Kind.SHARE_ALL_ON) && !settings.getBoolean("slack_delegation_enabled", false)) {
                return blocked("Slack handoffs are off, so there's nothing to share yet. Turn those on first.");
            }
            if (action.kind.needsYes() && !confirmed) {
                // Kept by its real name, so a yes can't reach a channel opened since.
                unconfirmed.add(channel == null ? action : new Action(action.kind, channel.name, ""));
                String question = ArcAppControl.question(action, channel == null ? "" : channel.name);
                questions.add(question);
                return Update.clarification("", question);
            }
            String done = carryOut(action, channel);
            acted = true;
            return Update.of(State.COMPLETED, done);
        } catch (IllegalArgumentException refused) {
            return blocked(refused.getMessage());
        }
    }

    private static Update blocked(String detail) { return Update.problem(State.BLOCKED, "", detail, Cause.SETTINGS); }

    private String carryOut(Action action, ArcChannels.Channel channel) {
        SharedPreferences.Editor edit = settings.edit();
        String slackChannel = settings.getString("slack_channel", "");
        switch (action.kind) {
            case VOICE_START:
                if (voiceChat) return "We're already talking.";
                show(Screen.VOICE);
                return "Starting voice chat.";
            case VOICE_END:
                if (!voiceChat) return "We're not in a voice chat right now.";
                show(Screen.END_VOICE);
                return "Okay, talk later.";
            case DICTATE:
                if (voiceChat) return "I'm already listening.";
                show(Screen.DICTATE);
                return "Go ahead, I'm listening.";
            case WAKE_ON:
                if (!wakeAllowed()) {
                    show(Screen.WAKE_PERMISSIONS);
                    return "I need the microphone and notifications for that. Allow them and I'll turn the wake word on.";
                }
                boolean already = settings.getBoolean("wake_enabled", false);
                save(edit.putBoolean("wake_enabled", true));
                return (already ? "The wake word's already on." : "The wake word's on.")
                        + (voiceChat ? " It starts listening when we end this chat." : " Say “Arc” when you need me.");
            case WAKE_OFF:
                save(edit.putBoolean("wake_enabled", false).remove("wake_token"));
                new Handler(Looper.getMainLooper()).post(() -> WakeWordService.stop(context));
                return "The wake word's off.";
            case WAKE_SHOW: return "The wake word is " + onOff(settings.getBoolean("wake_enabled", false)) + ".";
            case SETTINGS_OPEN:
                show(Screen.SETTINGS);
                return "Here are your settings.";
            case SETTINGS_SHOW: return summary(slackChannel);
            case MODEL_SHOW: return "I'm using " + model() + ".";
            case MODEL_SET:
                if (!ArcAppControl.validModel(action.value)) {
                    throw new IllegalArgumentException("I need the model's exact OpenRouter name, like " + ArcTaskService.DEFAULT_MODEL + ".");
                }
                String before = model();
                save(edit.putString("model", action.value));
                return "Switched to " + action.value + ". It was " + before + ", in case you want it back.";
            case HANDOFFS_ON:
                String hermes = settings.getString("slack_hermes_member", ""), boris = settings.getString("slack_boris_member", "");
                if (!SlackTaskClient.validChannel(slackChannel) || !SlackTaskClient.validMember(hermes)
                        || !SlackTaskClient.validMember(boris) || hermes.equals(boris)) {
                    show(Screen.SETTINGS);
                    throw new IllegalArgumentException("I need a Slack channel ID and member IDs for Hermes and Boris first. I've opened Settings so you can add them.");
                }
                save(edit.putBoolean("slack_delegation_enabled", true));
                return "Slack handoffs are on.";
            case HANDOFFS_OFF:
                // Turning them off in Settings clears both sharing choices too.
                save(edit.putBoolean("slack_delegation_enabled", false).putString("slack_public_channel", "").putString("slack_expanded_channel", ""));
                return "Slack handoffs are off, so I won't message Hermes or Boris.";
            case SHARE_LIMITED_ON: save(edit.putString("slack_public_channel", slackChannel)); return "Limited tasks are allowed there now.";
            case SHARE_LIMITED_OFF: save(edit.putString("slack_public_channel", "")); return "Limited tasks aren't allowed there anymore.";
            case SHARE_ALL_ON: save(edit.putString("slack_expanded_channel", slackChannel)); return "All agent tasks are allowed there now.";
            case SHARE_ALL_OFF: save(edit.putString("slack_expanded_channel", "")); return "I'll stick to limited tasks there.";
            case SLACK_CHANNEL:
                if (!SlackTaskClient.validChannel(action.value)) throw new IllegalArgumentException("That doesn't look like a Slack channel ID.");
                if (action.value.equals(slackChannel)) return "That's already the Slack channel.";
                // What was allowed in the old channel was never agreed for this one.
                save(edit.putString("slack_channel", action.value).putString("slack_public_channel", "").putString("slack_expanded_channel", ""));
                return "Slack channel changed to " + action.value + ". What I may post there is back to the strictest setting.";
            case SLACK_HERMES: case SLACK_BORIS:
                boolean forHermes = action.kind == Kind.SLACK_HERMES;
                String other = settings.getString(forHermes ? "slack_boris_member" : "slack_hermes_member", "");
                if (!SlackTaskClient.validMember(action.value) || action.value.equals(other)) {
                    throw new IllegalArgumentException("I need " + (forHermes ? "Hermes" : "Boris") + "'s own Slack member ID for that.");
                }
                save(edit.putString(forHermes ? "slack_hermes_member" : "slack_boris_member", action.value));
                return (forHermes ? "Hermes" : "Boris") + "'s member ID is " + action.value + " now.";
            case CHANNEL_LIST: return channels();
            case CHANNEL_CREATE:
                if (action.value.isEmpty()) return "What should I call it? Say something like “create a channel called Fitness”.";
                ArcChannels.Channel made = ArcChannels.create(context, action.value, action.extra, "");
                ArcChannels.open(context, made.id);
                return "Done, " + made.name + " is ready and open.";
            case CHANNEL_OPEN:
                ArcChannels.open(context, channel.id);
                return "You're in " + channel.name + " now.";
            case CHANNEL_RENAME:
                ArcChannels.update(context, channel.id, action.extra, null, null);
                return "Renamed " + channel.name + " to " + action.extra + ".";
            case CHANNEL_TOPIC:
                ArcChannels.update(context, channel.id, null, action.extra, null);
                return action.extra.isEmpty() ? "Cleared the topic of " + channel.name + "." : "Done, " + channel.name + " is about " + action.extra + " now.";
            case CHANNEL_DELETE:
                if (channel.id == this.channel) {
                    // Arc still has to answer here, so leave first and delete after that.
                    ArcChannels.open(context, ArcChannels.MAIN);
                    leftChannel = channel.id;
                    return "Okay, deleting " + channel.name + " and going back to your main channel.";
                }
                ArcChannels.delete(context, channel.id);
                return "Deleted " + channel.name + ".";
            case COPY: return copyLast();
            case KEYS:
                show(Screen.SETTINGS);
                return "I can't read out, send or change saved keys from chat. You can replace them in Settings, which I've opened.";
            case STOP: return "Nothing's running now.";
            case HELP: return ArcAppControl.HELP;
            default: throw new IllegalStateException("Unsupported command");
        }
    }

    private static void save(SharedPreferences.Editor edit) {
        if (!edit.commit()) throw new IllegalArgumentException("I couldn't save that setting.");
    }

    private boolean wakeAllowed() {
        NotificationManager notifications = context.getSystemService(NotificationManager.class);
        return context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
                && notifications != null && notifications.areNotificationsEnabled();
    }

    private String model() { return settings.getString("model", ArcTaskService.DEFAULT_MODEL); }

    // Never the values of keys or Slack IDs: the model may see this too.
    private String summary(String slackChannel) {
        boolean slack = settings.getBoolean("slack_delegation_enabled", false);
        String sharing = !slack || slackChannel.isEmpty() ? "" : slackChannel.equals(settings.getString("slack_expanded_channel", "")) ? ", for all agent tasks"
                : slackChannel.equals(settings.getString("slack_public_channel", "")) ? ", for limited tasks" : "";
        String keys;
        try {
            SecretStore secrets = new SecretStore(context);
            keys = "Your OpenRouter key is " + (secrets.get("openrouter_key").isEmpty() ? "missing" : "saved")
                    + " and Arc's Slack token is " + (secrets.get("slack_bot_access").isEmpty() ? "missing." : "saved.");
        } catch (Exception unavailable) { keys = "I couldn't check the saved keys."; }
        return "The wake word is " + onOff(settings.getBoolean("wake_enabled", false)) + ". I'm using " + model()
                + ". Slack handoffs are " + onOff(slack) + sharing + ". " + keys;
    }

    private String channels() {
        List<ArcChannels.Channel> all = ArcChannels.all(context);
        if (all.size() == 1) return "Just " + all.get(0).name + " so far.";
        StringBuilder text = new StringBuilder("You have ");
        for (int i = 0; i < all.size(); i++) text.append(i == 0 ? "" : i == all.size() - 1 ? " and " : ", ").append(all.get(i).name);
        return text.append(". You're in ").append(ArcChannels.current(context).name).append('.').toString();
    }

    private String copyLast() {
        List<ChatMemoryStore.Message> messages = memory.getArcMessages(channel);
        for (int i = messages.size() - 1; i >= 0; i--) {
            if (!"assistant".equals(messages.get(i).getRole())) continue;
            String text = ArcReplyFormat.parse(messages.get(i).getContent()).text;
            new Handler(Looper.getMainLooper()).post(() -> {
                ClipboardManager clipboard = context.getSystemService(ClipboardManager.class);
                if (clipboard != null) clipboard.setPrimaryClip(ClipData.newPlainText("Arc message", text));
            });
            return "Copied.";
        }
        return "There's nothing to copy yet.";
    }

    private static String onOff(boolean on) { return on ? "on" : "off"; }
}
