package dev.horizon.voice;

import android.content.Context;
import android.content.SharedPreferences;
import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.net.UnknownHostException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;

/** Direct Slack Web API client using Arc's validated bot token. */
final class SlackClient {
    private static final String WORKSPACE_ID = "T0CPR8C9RED";
    private static final String ARC_BOT_ID = "B0CPJSQH3MH";
    private final SharedPreferences prefs;
    private final SecretStore secrets;

    SlackClient(Context context, SecretStore secrets) {
        this.prefs = context.getSharedPreferences("settings", Context.MODE_PRIVATE);
        this.secrets = secrets;
    }


    JSONObject connectWithBotToken(String token) throws Exception {
        String botToken = token == null ? "" : token.trim();
        if (!botToken.startsWith("xoxb-")) {
            throw new IllegalArgumentException("Paste Arc's Slack Bot User OAuth Token (it starts with xoxb-).");
        }
        JSONObject identity = authTest(botToken);
        if (identity.optString("bot_id", "").trim().isEmpty()) {
            throw new IllegalStateException("That Slack token belongs to a user. Use Arc's Bot User OAuth Token (xoxb-…).");
        }
        if (!ARC_BOT_ID.equals(identity.optString("bot_id", "").trim())) {
            throw new IllegalStateException("That token is not Arc's Slack bot token.");
        }
        if (!WORKSPACE_ID.equals(identity.optString("team_id", "").trim())) {
            throw new IllegalStateException("That Arc bot token belongs to a different Slack workspace.");
        }
        saveTokens(botToken, "", 0);
        prefs.edit()
                .putString("slack_bot_user_id", identity.optString("user_id", ""))
                .putString("slack_bot_id", identity.optString("bot_id", ""))
                .commit();
        secrets.remove("slack_access");
        secrets.remove("slack_refresh");
        prefs.edit().remove("slack_expiry").apply();
        return identity;
    }

    private synchronized String accessToken() throws Exception {
        String token = secrets.get("slack_bot_access");
        long expiry = prefs.getLong("slack_bot_expiry", 0);
        if (token.isEmpty()) throw new IllegalStateException("Reconnect Slack to let Arc send messages as itself.");
        if (expiry == 0 || System.currentTimeMillis() < expiry - 60000) return token;
        String refresh = secrets.get("slack_bot_refresh");
        if (refresh.isEmpty()) throw new IllegalStateException("Slack sign-in expired. Connect Slack again.");
        String clientId = prefs.getString("slack_client_id", "");
        JSONObject data = postForm("https://slack.com/api/oauth.v2.access", new JSONObject()
                .put("grant_type", "refresh_token")
                .put("client_id", clientId)
                .put("refresh_token", refresh));
        requireOk(data);
        saveTokens(data.optString("access_token"), data.optString("refresh_token"), data.optLong("expires_in", 0));
        return secrets.get("slack_bot_access");
    }

    private synchronized void saveTokens(String access, String refresh, long expiresIn) throws Exception {
        secrets.put("slack_bot_access", access);
        if (!refresh.isEmpty()) secrets.put("slack_bot_refresh", refresh);
        else secrets.remove("slack_bot_refresh");
        long expiry = expiresIn > 0 ? System.currentTimeMillis() + expiresIn * 1000L : 0;
        prefs.edit().putLong("slack_bot_expiry", expiry).putBoolean("slack_connected", true).apply();
    }

    boolean isConnectedAsArc() {
        try {
            return !secrets.get("slack_bot_access").isEmpty()
                    && ARC_BOT_ID.equals(prefs.getString("slack_bot_id", ""));
        }
        catch (Exception ignored) { return false; }
    }

    Map<String, String> resolveMemberIds(Set<String> targets) throws Exception {
        Map<String, String> idsByTarget = new LinkedHashMap<>();
        if (targets == null || targets.isEmpty()) return idsByTarget;

        List<JSONObject> members = new ArrayList<>();
        String cursor = "";
        do {
            String address = "https://slack.com/api/users.list?limit=200";
            if (!cursor.isEmpty()) address += "&cursor=" + enc(cursor);
            JSONObject page = slackGet(address);
            if (!page.optBoolean("ok", false) && "missing_scope".equals(page.optString("error"))) {
                throw new IllegalStateException("Slack needs the users:read permission. Tap Connect Slack and authorize again.");
            }
            requireOk(page);
            JSONArray pageMembers = page.optJSONArray("members");
            if (pageMembers != null) {
                for (int i = 0; i < pageMembers.length(); i++) {
                    JSONObject member = pageMembers.optJSONObject(i);
                    if (member != null && !member.optBoolean("deleted", false)) members.add(member);
                }
            }
            JSONObject metadata = page.optJSONObject("response_metadata");
            cursor = metadata == null ? "" : metadata.optString("next_cursor", "").trim();
        } while (!cursor.isEmpty());

        for (String target : targets) {
            String normalized = normalizeTarget(target);
            if (normalized.isEmpty()) throw new IllegalStateException("A Slack target name is blank.");
            String matchedId = "";
            for (JSONObject member : members) {
                if (!matchesTarget(member, normalized)) continue;
                String id = member.optString("id", "").trim();
                if (id.isEmpty()) continue;
                if (!matchedId.isEmpty() && !matchedId.equals(id)) {
                    throw new IllegalStateException("More than one Slack member matches @" + target
                            + ". Enter a unique Slack username in Settings.");
                }
                matchedId = id;
            }
            if (matchedId.isEmpty()) {
                throw new IllegalStateException("No Slack member matches @" + target
                        + ". Check the exact username or display name in Settings.");
            }
            idsByTarget.put(target, matchedId);
        }
        return idsByTarget;
    }

    private static boolean matchesTarget(JSONObject member, String normalizedTarget) {
        if (normalizedTarget.equals(normalizeTarget(member.optString("name", "")))
                || normalizedTarget.equals(normalizeTarget(member.optString("real_name", "")))) return true;
        JSONObject profile = member.optJSONObject("profile");
        return profile != null && (normalizedTarget.equals(normalizeTarget(profile.optString("display_name", "")))
                || normalizedTarget.equals(normalizeTarget(profile.optString("real_name", "")))
                || normalizedTarget.equals(normalizeTarget(profile.optString("display_name_normalized", ""))));
    }

    private static String normalizeTarget(String target) {
        String value = target == null ? "" : target.trim();
        if (value.startsWith("@")) value = value.substring(1).trim();
        return value.toLowerCase(Locale.ROOT);
    }

    String postQuestion(String channel, Set<String> targetUserIds, String question) throws Exception {
        StringBuilder text = new StringBuilder();
        for (String userId : targetUserIds) {
            if (text.length() > 0) text.append(' ');
            text.append("<@").append(userId.trim()).append('>');
        }
        text.append(' ').append(question.trim());
        JSONObject data = slackPost("https://slack.com/api/chat.postMessage", new JSONObject()
                .put("channel", channel)
                .put("text", text.toString())
                .put("unfurl_links", false)
                .put("unfurl_media", false));
        requireOk(data);
        return data.getJSONObject("message").getString("ts");
    }

    List<String> waitForReplies(String channel, String rootTs, Set<String> expectedUsers, long timeoutMs,
                                Runnable onWaiting) throws Exception {
        long deadline = System.currentTimeMillis() + timeoutMs;
        while (System.currentTimeMillis() < deadline) {
            JSONObject data = slackGet("https://slack.com/api/conversations.replies?channel=" + enc(channel)
                    + "&ts=" + enc(rootTs) + "&limit=100");
            requireOk(data);
            JSONArray messages = data.optJSONArray("messages");
            if (messages != null) {
                List<String> answers = new ArrayList<>();
                Set<String> seen = new LinkedHashSet<>();
                for (int i = 1; i < messages.length(); i++) {
                    JSONObject message = messages.optJSONObject(i);
                    if (message == null) continue;
                    String user = message.optString("user", "");
                    String text = message.optString("text", "").trim();
                    if (expectedUsers.contains(user) && !text.isEmpty() && seen.add(user)) answers.add(text);
                }
                if (!answers.isEmpty() && (expectedUsers.size() == 1 || seen.size() >= expectedUsers.size())) return answers;
            }
            if (onWaiting != null) onWaiting.run();
            Thread.sleep(1800);
        }
        throw new IllegalStateException("Slack agents did not reply before the 90-second wait ended.");
    }

    JSONObject slackGet(String address) throws Exception {
        UnknownHostException lastDnsError = null;
        for (int attempt = 0; attempt < 3; attempt++) {
            HttpURLConnection connection = (HttpURLConnection) new URL(address).openConnection();
            try {
                connection.setRequestMethod("GET");
                connection.setInstanceFollowRedirects(false);
                connection.setConnectTimeout(15000);
                connection.setReadTimeout(20000);
                connection.setRequestProperty("Authorization", "Bearer " + accessToken());
                return readResponse(connection);
            } catch (UnknownHostException error) {
                lastDnsError = error;
                if (attempt == 2) break;
                Thread.sleep(500L * (attempt + 1));
            } finally {
                connection.disconnect();
            }
        }
        throw new IllegalStateException("Phone could not resolve Slack. Check the phone's internet or Private DNS, then try again.", lastDnsError);
    }

    JSONObject slackPost(String address, JSONObject body) throws Exception {
        UnknownHostException lastDnsError = null;
        for (int attempt = 0; attempt < 3; attempt++) {
            HttpURLConnection connection = (HttpURLConnection) new URL(address).openConnection();
            try {
                connection.setRequestMethod("POST");
                connection.setInstanceFollowRedirects(false);
                connection.setConnectTimeout(15000);
                connection.setReadTimeout(20000);
                connection.setDoOutput(true);
                connection.setRequestProperty("Authorization", "Bearer " + accessToken());
                connection.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                try (OutputStream out = connection.getOutputStream()) {
                    out.write(body.toString().getBytes(StandardCharsets.UTF_8));
                }
                return readResponse(connection);
            } catch (UnknownHostException error) {
                lastDnsError = error;
                if (attempt == 2) break;
                Thread.sleep(500L * (attempt + 1));
            } finally {
                connection.disconnect();
            }
        }
        throw new IllegalStateException("Phone could not resolve Slack. Check the phone's internet or Private DNS, then try again.", lastDnsError);
    }

    private static JSONObject authTest(String token) throws Exception {
        HttpURLConnection connection = (HttpURLConnection) new URL("https://slack.com/api/auth.test").openConnection();
        connection.setInstanceFollowRedirects(false);
        connection.setRequestMethod("POST");
        connection.setConnectTimeout(15000);
        connection.setReadTimeout(20000);
        connection.setDoOutput(true);
        connection.setRequestProperty("Authorization", "Bearer " + token);
        connection.setRequestProperty("Content-Type", "application/json; charset=utf-8");
        try (OutputStream out = connection.getOutputStream()) {
            out.write(new JSONObject().toString().getBytes(StandardCharsets.UTF_8));
        }
        JSONObject identity = readResponse(connection);
        requireOk(identity);
        return identity;
    }

    private static JSONObject postForm(String address, JSONObject body) throws Exception {
        HttpURLConnection connection = (HttpURLConnection) new URL(address).openConnection();
        connection.setInstanceFollowRedirects(false);
        connection.setRequestMethod("POST");
        connection.setConnectTimeout(15000);
        connection.setReadTimeout(20000);
        connection.setDoOutput(true);
        connection.setRequestProperty("Content-Type", "application/x-www-form-urlencoded; charset=utf-8");
        StringBuilder form = new StringBuilder();
        java.util.Iterator<String> keys = body.keys();
        while (keys.hasNext()) {
            String key = keys.next();
            if (form.length() > 0) form.append('&');
            form.append(enc(key)).append('=').append(enc(body.optString(key)));
        }
        try (OutputStream out = connection.getOutputStream()) {
            out.write(form.toString().getBytes(StandardCharsets.UTF_8));
        }
        return readResponse(connection);
    }

    private static JSONObject readResponse(HttpURLConnection connection) throws Exception {
        int code = connection.getResponseCode();
        if (code == 429) {
            String retry = connection.getHeaderField("Retry-After");
            long seconds = retry != null && retry.matches("[0-9]{1,5}") ? Long.parseLong(retry) : 60;
            throw new RateLimit(Math.max(1, seconds) * 1000);
        }
        InputStream stream = code >= 400 ? connection.getErrorStream() : connection.getInputStream();
        if (stream == null) {
            connection.disconnect();
            throw new IllegalStateException("Slack returned HTTP " + code);
        }
        String response;
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(stream, StandardCharsets.UTF_8))) {
            StringBuilder text = new StringBuilder();
            String line;
            while ((line = reader.readLine()) != null) {
                if (text.length() + line.length() > 262144) throw new IllegalStateException("Slack response too large");
                text.append(line);
            }
            response = text.toString();
        } finally {
            connection.disconnect();
        }
        JSONObject data = new JSONObject(response);
        if (code >= 400) throw new IllegalStateException("Slack returned HTTP " + code);
        return data;
    }

    static final class RateLimit extends Exception {
        final long delayMs;
        RateLimit(long delayMs) { this.delayMs = delayMs; }
    }

    static void requireOk(JSONObject data) {
        if (!data.optBoolean("ok", false)) {
            throw new ApiRejected(data.optString("error", "unknown_error"));
        }
    }

    static final class ApiRejected extends IllegalStateException {
        final String code;
        ApiRejected(String code) {
            super("Slack rejected the request");
            this.code = code;
        }
    }

    static String enc(String value) {
        try { return URLEncoder.encode(value, "UTF-8"); }
        catch (Exception ignored) { return ""; }
    }
}
