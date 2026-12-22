package dev.horizon.voice;

import android.content.Context;
import android.content.SharedPreferences;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.net.UnknownHostException;
import java.nio.charset.StandardCharsets;

import static dev.horizon.voice.SlackTaskSession.ApiRejected;
import static dev.horizon.voice.SlackTaskSession.RateLimit;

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
        throw new IOException("Phone could not resolve Slack. Check the phone's internet or Private DNS, then try again.", lastDnsError);
    }

    JSONObject slackPost(String address, JSONObject body) throws Exception {
        byte[] payload = body.toString().getBytes(StandardCharsets.UTF_8);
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
                connection.setFixedLengthStreamingMode(payload.length);
                try (OutputStream out = connection.getOutputStream()) {
                    out.write(payload);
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
            connection.disconnect();
            throw new RateLimit(Math.max(1, seconds) * 1000);
        }
        if (code >= 500 && code <= 599) {
            connection.disconnect();
            throw new IOException("Slack returned HTTP " + code);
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
        if (code >= 400) {
            if (Boolean.FALSE.equals(data.opt("ok"))) requireOk(data);
            throw new IllegalStateException("Slack returned HTTP " + code);
        }
        return data;
    }

    static void requireOk(JSONObject data) {
        if (!data.optBoolean("ok", false)) {
            throw new ApiRejected(data.optString("error", "unknown_error"));
        }
    }

    static String enc(String value) {
        try { return URLEncoder.encode(value, "UTF-8"); }
        catch (Exception ignored) { return ""; }
    }
}
