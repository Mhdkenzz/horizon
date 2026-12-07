package dev.horizon.voice;

import android.content.SharedPreferences;
import android.os.SystemClock;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;

import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;
import static dev.horizon.voice.SlackClient.enc;
import static dev.horizon.voice.SlackClient.requireOk;

/** Slack is a transport, not proof of acceptance or desktop execution. */
final class SlackTaskClient {
    private static final String API = "https://slack.com/api/";
    private final SharedPreferences prefs;
    private final SlackClient slack;

    SlackTaskClient(SharedPreferences prefs, SlackClient slack) {
        this.prefs = prefs;
        this.slack = slack;
    }

    static boolean validMember(String id) { return id.matches("[UW][A-Z0-9]{8,31}"); }
    static boolean validChannel(String id) { return id.matches("[CG][A-Z0-9]{8,31}"); }

    Update delegate(ArcOrchestrator.Job job, Consumer<Update> progress, BooleanSupplier stop) throws Exception {
        boolean desktop = job.capability.desktop();
        if (!desktop && (job.capability != ArcOrchestrator.Capability.CLOUD_LOOKUP || !job.publicLookup)) {
            Update blocked = ArcOrchestrator.borisBlocked(job);
            return Update.of(State.BLOCKED, blocked.detail + " Slack handoffs do not send private account requests.");
        }
        if (job.capability == ArcOrchestrator.Capability.DESKTOP_OTHER) {
            return Update.of(State.BLOCKED, "Arc only hands off window placement, opening a named installed app, or checking open apps. Nothing was sent.");
        }
        if (job.capability == ArcOrchestrator.Capability.WINDOWS
                && job.request.toLowerCase(java.util.Locale.ROOT).matches("(?s).*\\b(?:e-?mails?|gmail|outlook|inbox(?:es)?|calendar|google drive|passwords?|credentials?|tokens?)\\b.*")) {
            return Update.of(State.BLOCKED, "Give only the windows and displays to move. Arc won't send a request involving private accounts in Slack. Nothing was sent.");
        }
        String channel = prefs.getString("slack_channel", "");
        String peer = prefs.getString(desktop ? "slack_hermes_member" : "slack_boris_member", "");
        String agent = desktop ? "Hermes" : "Boris";
        if (!prefs.getBoolean("slack_delegation_enabled", false) || !validChannel(channel)
                || !validMember(peer) || !slack.isConnectedAsArc()) {
            return Update.of(State.BLOCKED, "Configure " + agent + " and approve the Slack channel in Arc Settings. Nothing was sent.");
        }
        String own = prefs.getString("slack_bot_user_id", "");
        try {
            String blocker = destinationBlocker(channel, own, peer, job);
            if (blocker != null) return Update.of(State.BLOCKED, blocker);
        } catch (SlackClient.ApiRejected rejected) {
            String detail;
            switch (rejected.code) {
                case "missing_scope": detail = "Arc’s Slack app is missing permission to read this channel’s details (channels:read for public channels, groups:read for private channels)."; break;
                case "not_in_channel":
                case "channel_not_found": detail = "Arc’s Slack bot can’t access the selected channel. Check its membership and the channel ID."; break;
                case "invalid_auth":
                case "token_revoked":
                case "account_inactive": detail = "Slack rejected Arc’s saved bot token. Reconnect Arc’s Slack bot in Settings."; break;
                default: detail = "Slack denied Arc’s channel verification.";
            }
            return Update.of(State.BLOCKED, detail + " Nothing was sent.");
        } catch (Exception failure) {
            return Update.of(State.BLOCKED, "Arc couldn’t reach Slack to verify the channel. Nothing was sent.");
        }
        if (stop.getAsBoolean()) return Update.of(State.CANCELLED, "Cancelled before sending to Slack.");

        String root;
        try {
            JSONObject response = slack.slackPost(API + "chat.postMessage", new JSONObject()
                    .put("channel", channel).put("text", "<@" + peer + "> " + taskMessage(job))
                    .put("unfurl_links", false).put("unfurl_media", false).put("link_names", false));
            requireOk(response);
            root = response.getString("ts");
            if (!channel.equals(response.optString("channel")) || !root.matches("[0-9]{1,16}\\.[0-9]{1,9}")) {
                throw new IllegalStateException("Unconfirmed Slack receipt");
            }
        } catch (Exception failure) {
            return Update.of(State.FAILED, "Slack did not confirm delivery. Check the channel before retrying.");
        }
        progress.accept(SlackTaskSession.sent(job, root));
        long[] nextPoll = {0};
        try {
            return new SlackTaskSession(SystemClock::elapsedRealtime, SystemClock::sleep)
                    .waitForReply(peer, root, job.id, job.timeoutMs, () -> {
                        if (SystemClock.elapsedRealtime() < nextPoll[0]) return Collections.emptyList();
                        try { return threadReplies(channel, root); }
                        catch (SlackClient.RateLimit limited) {
                            nextPoll[0] = SystemClock.elapsedRealtime() + limited.delayMs;
                            return Collections.emptyList();
                        } catch (Exception failure) { throw new IllegalStateException("Slack reply lookup failed", failure); }
                    }, body -> result(job, root, body), progress, stop, job);
        } catch (RuntimeException failure) {
            return new Update(State.FAILED, root, "Sent to Slack, but replies could not be read. Check the thread before retrying.");
        }
    }

    private String destinationBlocker(String channel, String own, String peer, ArcOrchestrator.Job job) throws Exception {
        String unavailable = "Arc could not verify an eligible Slack channel containing both bots. Nothing was sent.";
        if (!validMember(own) || peer.equals(own)) return unavailable;
        JSONObject info = slack.slackGet(API + "conversations.info?channel=" + enc(channel));
        requireOk(info);
        JSONObject c = info.getJSONObject("channel");
        if (!channel.equals(c.optString("id")) || !c.optBoolean("is_channel") && !c.optBoolean("is_group")
                || !SlackTaskSession.privateChannel(true, c.optBoolean("is_shared"), c.optBoolean("is_ext_shared")
                        || c.optBoolean("is_pending_ext_shared"), c.optBoolean("is_org_shared"),
                c.optBoolean("is_archived") || c.optBoolean("is_frozen") || c.optBoolean("is_read_only"), true,
                c.optBoolean("is_im") || c.optBoolean("is_mpim") || c.optBoolean("is_thread_only"))) return unavailable;
        if (!c.optBoolean("is_private")) {
            if (!channel.equals(prefs.getString("slack_public_channel", ""))) return "Approve public-channel handoffs in Arc Settings or choose a private Slack channel. Nothing was sent.";
            if (!SlackTaskSession.publicTask(job)) return "This task requires a private Slack channel. In a public channel, Arc only sends simple city lookups and read-only Calculator or Clock checks. Nothing was sent.";
        }
        JSONObject members = slack.slackGet(API + "conversations.members?channel=" + enc(channel) + "&limit=200");
        requireOk(members);
        JSONArray list = members.getJSONArray("members");
        boolean arcPresent = false;
        boolean peerPresent = false;
        for (int i = 0; i < list.length(); i++) {
            arcPresent |= own.equals(list.optString(i));
            peerPresent |= peer.equals(list.optString(i));
        }
        return arcPresent && peerPresent ? null : unavailable;
    }

    private static String taskMessage(ArcOrchestrator.Job job) {
        String query = job.request;
        String rules;
        switch (job.capability) {
            case WINDOWS:
                rules = "Only change the placement or mode of the specified existing windows. Never read app contents or execute commands. If ambiguous, do not act. Recheck after acting. Return JSON: "
                        + "{\"status\":\"observed\",\"placements\":[{\"app\":\"name\",\"target_display\":\"ID\",\"actual_display\":\"ID\","
                        + "\"target_mode\":\"windowed|maximized|fullscreen\",\"actual_mode\":\"windowed|maximized|fullscreen\"}]}";
                break;
            case DESKTOP_APP:
                query = ArcDelegationSkills.appName(job.request);
                rules = "Open only that existing installed app; do not open files, use a shell, or install anything. Verify it is open, then return JSON: {\"status\":\"app_visible\",\"app\":\"name\"}";
                break;
            case DESKTOP_STATUS:
                String app = ArcDelegationSkills.statusApp(job.request);
                if (app == null) {
                    rules = "Inspect open apps read-only. No window titles, files or screenshots. Return JSON: {\"status\":\"apps_observed\",\"apps\":[\"name\"]}";
                } else {
                    query = app;
                    rules = "Check only whether the named app is open, read-only. Do not open it or list any other apps, titles, files or screenshots. Return JSON: {\"status\":\"app_checked\",\"app\":\"name\",\"open\":true} (use false if closed). If you cannot verify, use ARC_BLOCKED.";
                }
                break;
            default:
                query = query.replaceFirst("(?i)^(?:please )?(?:ask|tell) boris to ", "");
                rules = "Look up public information only. Do not access personal accounts or modify anything. Lead with the answer, use one to three short sentences when enough, and cite public sources using labeled Markdown links. Use bullets instead of tables if needed.";
        }
        return "ARC_TASK " + job.id + " " + job.capability.name() + "\n"
                + "Reply only in this thread; do not mention any agents. Keep the status line plain, with no code fences. "
                + "If sending an interim acknowledgment, use ARC_ACCEPTED " + job.id + ". "
                + "Finish with ARC_RESULT " + job.id + " on the first line and the result below it, "
                + "or use ARC_BLOCKED " + job.id + " or ARC_CLARIFY " + job.id + " if unable to finish. " + rules + "\nRequest: "
                + (query == null ? "Unclear" : query.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"));
    }

    private static Update result(ArcOrchestrator.Job job, String root, String body) {
        switch (job.capability) {
            case WINDOWS: return DesktopResult.observed(root, body, job.request);
            case DESKTOP_APP:
            case DESKTOP_STATUS: return DesktopResult.observedDesktop(root, body, job);
            default: return new Update(State.COMPLETED, root, body);
        }
    }

    private List<SlackTaskSession.Reply> threadReplies(String channel, String root) throws Exception {
        String base = API + "conversations.replies?channel=" + enc(channel) + "&ts=" + enc(root) + "&limit=15";
        List<SlackTaskSession.Reply> replies = new ArrayList<>();
        String cursor = "";
        for (int page = 0; page < 3; page++) {
            JSONObject data = slack.slackGet(base + (cursor.isEmpty() ? "" : "&cursor=" + enc(cursor)));
            requireOk(data);
            JSONArray messages = data.getJSONArray("messages");
            for (int i = 0; i < messages.length(); i++) {
                JSONObject m = messages.getJSONObject(i);
                if (m.has("edited") || m.optBoolean("is_deleted")) continue;
                replies.add(new SlackTaskSession.Reply(m.optString("user"), m.optString("thread_ts"),
                        m.optString("ts"), m.optString("text")));
            }
            JSONObject meta = data.optJSONObject("response_metadata");
            cursor = meta == null ? "" : meta.optString("next_cursor");
            if (cursor.isEmpty()) return replies;
        }
        throw new IllegalStateException("Slack task thread exceeded its reply limit");
    }
}
