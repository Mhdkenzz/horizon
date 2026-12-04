package dev.horizon.voice;

import android.content.Context;
import android.content.SharedPreferences;
import android.net.Uri;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

/** Direct Slack Web API client using the phone owner's PKCE user-token grant. */
final class SlackClient {
    static final String REDIRECT_URI = "dev.horizon.voice://slack-callback";
    private final SharedPreferences prefs;
    private final SecretStore secrets;

    SlackClient(Context context, SecretStore secrets) {
        this.prefs = context.getSharedPreferences("settings", Context.MODE_PRIVATE);
        this.secrets = secrets;
    }

    String authorizationUrl(String clientId, String verifier, String state) {
        String challenge = Crypto.sha256Url(verifier);
        return "https://slack.com/oauth/v2/authorize?client_id=" + enc(clientId)
                + "&user_scope=" + enc("chat:write,channels:history,groups:history")
                + "&redirect_uri=" + enc(REDIRECT_URI)
                + "&state=" + enc(state)
                + "&code_challenge=" + enc(challenge)
                + "&code_challenge_method=S256";
    }

    void exchangeCode(String clientId, String code, String verifier) throws Exception {
        JSONObject data = postForm("https://slack.com/api/oauth.v2.access", new JSONObject()
                .put("client_id", clientId)
                .put("code", code)
                .put("code_verifier", verifier)
                .put("redirect_uri", REDIRECT_URI));
        requireOk(data);
        JSONObject authedUser = data.optJSONObject("authed_user");
        if (authedUser == null || !authedUser.has("access_token")) {
            throw new IllegalStateException("Slack did not return a user token. Check the mobile app's user scopes.");
        }
        saveTokens(authedUser.optString("access_token"), authedUser.optString("refresh_token"),
                authedUser.optLong("expires_in", 0));
    }

    private synchronized String accessToken() throws Exception {
        String token = secrets.get("slack_access");
        long expiry = prefs.getLong("slack_expiry", 0);
        if (token.isEmpty()) throw new IllegalStateException("Connect Slack first in Settings.");
        if (expiry == 0 || System.currentTimeMillis() < expiry - 60000) return token;
        String refresh = secrets.get("slack_refresh");
        if (refresh.isEmpty()) throw new IllegalStateException("Slack sign-in expired. Connect Slack again.");
        String clientId = prefs.getString("slack_client_id", "");
        JSONObject data = postForm("https://slack.com/api/oauth.v2.access", new JSONObject()
                .put("grant_type", "refresh_token")
                .put("client_id", clientId)
                .put("refresh_token", refresh));
        requireOk(data);
        JSONObject user = data.optJSONObject("authed_user");
        if (user == null) user = data;
        saveTokens(user.optString("access_token", data.optString("access_token")),
                user.optString("refresh_token", data.optString("refresh_token")),
                user.optLong("expires_in", data.optLong("expires_in", 0)));
        return secrets.get("slack_access");
    }

    private synchronized void saveTokens(String access, String refresh, long expiresIn) throws Exception {
        secrets.put("slack_access", access);
        if (!refresh.isEmpty()) secrets.put("slack_refresh", refresh);
        long expiry = expiresIn > 0 ? System.currentTimeMillis() + expiresIn * 1000L : 0;
        prefs.edit().putLong("slack_expiry", expiry).putBoolean("slack_connected", true).apply();
    }

    String postQuestion(String channel, String targetUserId, String question) throws Exception {
        String mention = "<@" + targetUserId.trim() + ">";
        JSONObject data = slackPost("https://slack.com/api/chat.postMessage", new JSONObject()
                .put("channel", channel)
                .put("text", mention + " " + question)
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

    private JSONObject slackGet(String address) throws Exception {
        HttpURLConnection connection = (HttpURLConnection) new URL(address).openConnection();
        connection.setRequestMethod("GET");
        connection.setConnectTimeout(15000);
        connection.setReadTimeout(20000);
        connection.setRequestProperty("Authorization", "Bearer " + accessToken());
        return readResponse(connection);
    }

    private JSONObject slackPost(String address, JSONObject body) throws Exception {
        HttpURLConnection connection = (HttpURLConnection) new URL(address).openConnection();
        connection.setRequestMethod("POST");
        connection.setConnectTimeout(15000);
        connection.setReadTimeout(20000);
        connection.setDoOutput(true);
        connection.setRequestProperty("Authorization", "Bearer " + accessToken());
        connection.setRequestProperty("Content-Type", "application/json; charset=utf-8");
        try (OutputStream out = connection.getOutputStream()) {
            out.write(body.toString().getBytes(StandardCharsets.UTF_8));
        }
        return readResponse(connection);
    }

    private static JSONObject postForm(String address, JSONObject body) throws Exception {
        HttpURLConnection connection = (HttpURLConnection) new URL(address).openConnection();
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
        InputStream stream = code >= 400 ? connection.getErrorStream() : connection.getInputStream();
        String response;
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(stream, StandardCharsets.UTF_8))) {
            StringBuilder text = new StringBuilder();
            String line;
            while ((line = reader.readLine()) != null) text.append(line);
            response = text.toString();
        } finally {
            connection.disconnect();
        }
        JSONObject data = new JSONObject(response);
        if (code >= 400) throw new IllegalStateException("Slack returned HTTP " + code);
        return data;
    }

    private static void requireOk(JSONObject data) {
        if (!data.optBoolean("ok", false)) {
            throw new IllegalStateException("Slack error: " + data.optString("error", "unknown_error"));
        }
    }

    static String enc(String value) {
        try { return URLEncoder.encode(value, "UTF-8"); }
        catch (Exception ignored) { return ""; }
    }
}

final class Crypto {
    static String sha256Url(String value) {
        try {
            byte[] digest = java.security.MessageDigest.getInstance("SHA-256")
                    .digest(value.getBytes(StandardCharsets.US_ASCII));
            return android.util.Base64.encodeToString(digest,
                    android.util.Base64.URL_SAFE | android.util.Base64.NO_WRAP | android.util.Base64.NO_PADDING);
        } catch (Exception error) { throw new IllegalStateException(error); }
    }

    static String randomVerifier() {
        byte[] bytes = new byte[32];
        new java.security.SecureRandom().nextBytes(bytes);
        return android.util.Base64.encodeToString(bytes,
                android.util.Base64.URL_SAFE | android.util.Base64.NO_WRAP | android.util.Base64.NO_PADDING);
    }
}
