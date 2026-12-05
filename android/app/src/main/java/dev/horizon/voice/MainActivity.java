package dev.horizon.voice;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.os.Bundle;
import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.speech.tts.TextToSpeech;
import android.text.InputType;
import android.text.util.Linkify;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.HorizontalScrollView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import android.text.method.LinkMovementMethod;
import android.graphics.drawable.GradientDrawable;

import org.json.JSONArray;
import org.json.JSONObject;

import java.security.SecureRandom;
import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public final class MainActivity extends Activity implements TextToSpeech.OnInitListener {
    private static final int REQUEST_AUDIO = 41;
    private static final int REQUEST_BLUETOOTH = 42;
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private SharedPreferences prefs;
    private SecretStore secrets;
    private SlackClient slack;
    private ChatMemoryStore memory;
    private TextToSpeech tts;
    private SpeechRecognizer speech;
    private TextView status;
    private LinearLayout transcript;
    private View emptyState;
    private EditText apiKeyField;
    private EditText modelField;
    private EditText clientIdField;
    private EditText channelField;
    private EditText slackBotTokenField;
    private EditText hermesTargetField;
    private EditText borisTargetField;
    private EditText questionField;
    private ScrollView setupPanel;
    private ScrollView conversationScroll;
    private final List<Button> routeButtons = new ArrayList<>();
    private int selectedRoute;
    private Button sendButton;
    private Button micButton;
    private Button connectSlackButton;
    private boolean speechPermissionPending;
    private boolean bluetoothPermissionDenied;

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE
                | WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_HIDDEN);
        getWindow().setStatusBarColor(0xff101827);
        getWindow().setNavigationBarColor(0xff101827);
        prefs = getSharedPreferences("settings", MODE_PRIVATE);
        String oldHermesTarget = prefs.getString("hermes_target", "").trim();
        if (oldHermesTarget.equalsIgnoreCase("Muhammed Kenz")) {
            prefs.edit().putString("hermes_target", "Hermes").apply();
        }
        memory = new ChatMemoryStore(this);
        try {
            secrets = new SecretStore(this);
            slack = new SlackClient(this, secrets);
        } catch (Exception error) {
            Toast.makeText(this, "Secure storage could not start: " + error.getMessage(), Toast.LENGTH_LONG).show();
        }
        tts = new TextToSpeech(this, this);
        buildUi();
        handleSlackCallback(getIntent());
    }

    private void buildUi() {
        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(dp(16), dp(10), dp(16), dp(10));
        page.setBackgroundColor(0xff101827);

        LinearLayout header = new LinearLayout(this);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);
        TextView title = new TextView(this);
        title.setText("Arc");
        title.setTextSize(26);
        title.setTextColor(0xfff4f7fb);
        title.setTypeface(null, 1);
        header.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        Button setupToggle = button("⚙  Settings");
        setupToggle.setId(R.id.setup_toggle);
        setupToggle.setBackgroundTintList(android.content.res.ColorStateList.valueOf(0xff1b2637));
        setupToggle.setTextColor(0xffdce6f2);
        header.addView(setupToggle);
        page.addView(header, new LinearLayout.LayoutParams(-1, dp(48)));

        setupPanel = new ScrollView(this);
        setupPanel.setId(R.id.setup_panel);
        setupPanel.setFillViewport(true);
        setupPanel.setBackgroundColor(0xff172233);
        setupPanel.setVisibility(View.GONE);
        LinearLayout setupContent = new LinearLayout(this);
        setupContent.setOrientation(LinearLayout.VERTICAL);
        setupContent.setPadding(dp(12), dp(8), dp(12), dp(8));
        TextView settingsTitle = section("Connections and setup");
        setupContent.addView(settingsTitle);
        apiKeyField = field("OpenRouter API key (saved encrypted on this phone)", true);
        setupContent.addView(apiKeyField);
        modelField = field("OpenRouter model", false);
        modelField.setText(prefs.getString("model", "nvidia/nemotron-3-ultra-550b-a55b:free"));
        setupContent.addView(modelField);
        clientIdField = field("Slack mobile OAuth client ID", false);
        clientIdField.setText(prefs.getString("slack_client_id", ""));
        setupContent.addView(clientIdField);
        slackBotTokenField = field("Arc Slack bot token (xoxb-…, saved encrypted)", true);
        setupContent.addView(slackBotTokenField);
        channelField = field("Slack bridge channel ID", false);
        channelField.setText(prefs.getString("slack_channel", ""));
        setupContent.addView(channelField);
        hermesTargetField = field("Hermes Slack bot name", false);
        hermesTargetField.setText(prefs.getString("hermes_target", "Hermes"));
        setupContent.addView(hermesTargetField);
        borisTargetField = field("Boris Slack username (muhammedkenz2020-boris)", false);
        borisTargetField.setText(prefs.getString("boris_target", "muhammedkenz2020-boris"));
        setupContent.addView(borisTargetField);

        Button save = button("Save settings");
        save.setOnClickListener(v -> saveSettings());
        setupContent.addView(save);

        connectSlackButton = button("Connect Slack as Arc bot");
        connectSlackButton.setOnClickListener(v -> connectSlackBot());
        setupContent.addView(connectSlackButton);
        setupPanel.addView(setupContent);
        LinearLayout.LayoutParams setupParams = new LinearLayout.LayoutParams(-1, dp(340));
        setupParams.bottomMargin = dp(8);
        page.addView(setupPanel, setupParams);
        setupToggle.setOnClickListener(v -> {
            boolean opening = setupPanel.getVisibility() != View.VISIBLE;
            setupPanel.setVisibility(opening ? View.VISIBLE : View.GONE);
            setupToggle.setText(opening ? "✕  Close" : "⚙  Settings");
        });

        TextView routeTitle = new TextView(this);
        routeTitle.setText("ROUTE");
        routeTitle.setTextColor(0xff8291a5);
        routeTitle.setTextSize(10);
        routeTitle.setTypeface(null, 1);
        routeTitle.setPadding(0, dp(8), 0, dp(5));
        page.addView(routeTitle);
        HorizontalScrollView routeScroller = new HorizontalScrollView(this);
        routeScroller.setHorizontalScrollBarEnabled(false);
        LinearLayout routes = new LinearLayout(this);
        routes.setOrientation(LinearLayout.HORIZONTAL);
        addRouteButton(routes, R.id.route_openrouter, "Arc", 0);
        addRouteButton(routes, R.id.route_auto, "Auto", -1);
        addRouteButton(routes, R.id.route_hermes, "Hermes", 1);
        addRouteButton(routes, R.id.route_boris, "Boris", 2);
        addRouteButton(routes, R.id.route_both, "Both", 3);
        routeScroller.addView(routes);
        page.addView(routeScroller);
        selectRoute(0);

        LinearLayout chatHeading = new LinearLayout(this);
        chatHeading.setOrientation(LinearLayout.HORIZONTAL);
        chatHeading.setGravity(Gravity.CENTER_VERTICAL);
        TextView chatTitle = new TextView(this);
        chatTitle.setText("Chat");
        chatTitle.setTextColor(0xffdce6f2);
        chatTitle.setTextSize(16);
        chatTitle.setTypeface(null, 1);
        chatTitle.setPadding(0, dp(7), 0, dp(4));
        chatHeading.addView(chatTitle, new LinearLayout.LayoutParams(0, -2, 1));
        page.addView(chatHeading);

        conversationScroll = new ScrollView(this);
        conversationScroll.setFillViewport(true);
        conversationScroll.setClipToPadding(false);
        conversationScroll.setVerticalScrollBarEnabled(false);
        transcript = new LinearLayout(this);
        transcript.setOrientation(LinearLayout.VERTICAL);
        transcript.setPadding(dp(2), dp(8), dp(2), dp(12));
        emptyState = createEmptyState();
        transcript.addView(emptyState, new LinearLayout.LayoutParams(-1, -1));
        conversationScroll.addView(transcript);
        page.addView(conversationScroll, new LinearLayout.LayoutParams(-1, 0, 1));

        status = new TextView(this);
        status.setTextColor(0xff8fd4c2);
        status.setTextSize(11);
        status.setSingleLine(true);
        status.setEllipsize(android.text.TextUtils.TruncateAt.END);
        status.setPadding(dp(2), dp(4), dp(2), dp(6));
        status.setText(slack != null && slack.isConnectedAsArc()
                ? "Ready · Slack connected as Arc" : "Ready · Slack not connected");
        page.addView(status);

        LinearLayout composer = new LinearLayout(this);
        composer.setOrientation(LinearLayout.HORIZONTAL);
        composer.setGravity(Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL);
        composer.setPadding(0, dp(4), 0, dp(4));
        questionField = field("Message Arc…", false);
        questionField.setMinLines(1);
        questionField.setMaxLines(4);
        questionField.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE | InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        questionField.setImeOptions(EditorInfo.IME_ACTION_SEND);
        questionField.setBackground(drawable(0xff1b2637, 22));
        questionField.setPadding(dp(14), dp(10), dp(14), dp(10));
        questionField.setTextSize(15);
        LinearLayout.LayoutParams composerFieldParams = new LinearLayout.LayoutParams(0, -2, 1);
        composerFieldParams.rightMargin = dp(6);
        composer.addView(questionField, composerFieldParams);
        micButton = button("🎙");
        micButton.setContentDescription("Speak");
        micButton.setBackground(drawable(0xff1b2637, 24));
        micButton.setTextColor(0xffdce6f2);
        sendButton = button("↑");
        sendButton.setContentDescription("Send message");
        sendButton.setTextSize(22);
        sendButton.setMinWidth(dp(48));
        composer.addView(micButton, new LinearLayout.LayoutParams(dp(48), dp(48)));
        LinearLayout.LayoutParams sendParams = new LinearLayout.LayoutParams(dp(48), dp(48));
        sendParams.leftMargin = dp(6);
        composer.addView(sendButton, sendParams);
        page.addView(composer);
        micButton.setOnClickListener(v -> startSpeechInput());
        sendButton.setOnClickListener(v -> submitQuestion());
        questionField.setOnEditorActionListener((view, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_SEND) { submitQuestion(); return true; }
            return false;
        });
        setContentView(page);
        restoreLatestConversation();
    }

    private void restoreLatestConversation() {
        worker.execute(() -> {
            try {
                List<ChatMemoryStore.Message> saved = memory.getLatestMessages();
                if (saved.isEmpty()) return;
                runOnUiThread(() -> {
                    if (transcript == null) return;
                    transcript.removeView(emptyState);
                    for (ChatMemoryStore.Message message : saved) {
                        addMessageBubble(message.getRole(), message.getContent());
                    }
                });
            } catch (Exception error) {
                runOnUiThread(() -> setStatus("Local chat memory could not be loaded."));
            }
        });
    }

    private TextView section(String value) {
        TextView text = new TextView(this);
        text.setText(value);
        text.setTextColor(0xffdce6f2);
        text.setTextSize(18);
        text.setTypeface(null, 1);
        text.setPadding(0, dp(10), 0, dp(7));
        return text;
    }

    private GradientDrawable drawable(int color, int radiusDp) {
        GradientDrawable background = new GradientDrawable();
        background.setColor(color);
        background.setCornerRadius(dp(radiusDp));
        return background;
    }

    private View createEmptyState() {
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setGravity(Gravity.CENTER);
        content.setPadding(dp(24), dp(16), dp(24), dp(24));

        TextView mark = new TextView(this);
        mark.setText("A");
        mark.setGravity(Gravity.CENTER);
        mark.setTextColor(0xff101827);
        mark.setTextSize(20);
        mark.setTypeface(null, 1);
        mark.setBackground(drawable(0xff89d7c1, 24));
        content.addView(mark, new LinearLayout.LayoutParams(dp(48), dp(48)));

        TextView greeting = new TextView(this);
        greeting.setText("What can I help with?");
        greeting.setTextColor(0xffe8eef7);
        greeting.setTextSize(18);
        greeting.setTypeface(null, 1);
        greeting.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams greetingParams = new LinearLayout.LayoutParams(-2, -2);
        greetingParams.topMargin = dp(16);
        content.addView(greeting, greetingParams);

        TextView hint = new TextView(this);
        hint.setText("Ask Arc, or choose Hermes or Boris above.");
        hint.setTextColor(0xff9eacc0);
        hint.setTextSize(13);
        hint.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams hintParams = new LinearLayout.LayoutParams(-2, -2);
        hintParams.topMargin = dp(6);
        content.addView(hint, hintParams);
        return content;
    }

    private void addMessageBubble(String role, String content) {
        if (emptyState != null && emptyState.getParent() == transcript) transcript.removeView(emptyState);
        boolean fromUser = "user".equals(role);
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.VERTICAL);
        row.setGravity(fromUser ? Gravity.END : Gravity.START);
        LinearLayout.LayoutParams rowParams = new LinearLayout.LayoutParams(-1, -2);
        rowParams.bottomMargin = dp(12);
        transcript.addView(row, rowParams);

        TextView speaker = new TextView(this);
        speaker.setText(fromUser ? "You" : "Arc");
        speaker.setTextColor(fromUser ? 0xff89d7c1 : 0xff9eacc0);
        speaker.setTextSize(11);
        speaker.setTypeface(null, 1);
        speaker.setPadding(dp(4), 0, dp(4), dp(4));
        row.addView(speaker);

        TextView bubble = new TextView(this);
        bubble.setText(content);
        bubble.setTextColor(0xfff4f7fb);
        bubble.setTextSize(15);
        bubble.setPadding(dp(14), dp(10), dp(14), dp(10));
        bubble.setBackground(drawable(fromUser ? 0xff24534e : 0xff1b2637, 18));
        bubble.setMaxWidth(dp(340));
        bubble.setTextIsSelectable(true);
        Linkify.addLinks(bubble, Linkify.WEB_URLS | Linkify.EMAIL_ADDRESSES);
        bubble.setMovementMethod(LinkMovementMethod.getInstance());
        LinearLayout.LayoutParams bubbleParams = new LinearLayout.LayoutParams(-2, -2);
        bubbleParams.leftMargin = fromUser ? dp(36) : 0;
        bubbleParams.rightMargin = fromUser ? 0 : dp(36);
        row.addView(bubble, bubbleParams);
        row.setAlpha(0f);
        row.setTranslationY(dp(6));
        row.animate().alpha(1f).translationY(0f).setDuration(140).start();
        if (conversationScroll != null) {
            conversationScroll.post(() -> conversationScroll.fullScroll(View.FOCUS_DOWN));
        }
    }

    private void addRouteButton(LinearLayout row, int id, String label, int route) {
        Button choice = button(label);
        choice.setId(id);
        choice.setTag(route);
        choice.setMinWidth(dp(76));
        choice.setMinHeight(dp(38));
        choice.setTextSize(12);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-2, dp(38));
        params.rightMargin = dp(6);
        row.addView(choice, params);
        routeButtons.add(choice);
        choice.setOnClickListener(v -> selectRoute((Integer) v.getTag()));
    }

    private void selectRoute(int route) {
        selectedRoute = route;
        for (Button choice : routeButtons) {
            boolean selected = ((Integer) choice.getTag()) == route;
            choice.setSelected(selected);
            choice.setBackgroundTintList(android.content.res.ColorStateList.valueOf(
                    selected ? 0xff89d7c1 : 0xff1b2637));
            choice.setTextColor(selected ? 0xff101827 : 0xffdce6f2);
        }
    }

    private EditText field(String hint, boolean password) {
        EditText input = new EditText(this);
        input.setSingleLine(!hint.contains("channel ID") && !hint.contains("member ID"));
        input.setHint(hint);
        input.setTextColor(0xfff6f8fb);
        input.setHintTextColor(0xff8995a7);
        input.setTextSize(15);
        input.setPadding(dp(12), dp(8), dp(12), dp(8));
        input.setBackgroundColor(0xff1b2637);
        if (password) input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-1, -2);
        params.bottomMargin = dp(9);
        input.setLayoutParams(params);
        return input;
    }

    private Button button(String label) {
        Button button = new Button(this);
        button.setText(label);
        button.setTransformationMethod(null);
        button.setTextColor(0xff101827);
        button.setBackgroundTintList(android.content.res.ColorStateList.valueOf(0xff89d7c1));
        return button;
    }

    private int dp(int value) { return (int) (value * getResources().getDisplayMetrics().density); }

    private void saveSettings() {
        try {
            String enteredKey = apiKeyField.getText().toString().trim();
            if (!enteredKey.isEmpty()) secrets.put("openrouter_key", enteredKey);
            boolean settingsSaved = prefs.edit()
                    .putString("model", modelField.getText().toString().trim())
                    .putString("slack_client_id", clientIdField.getText().toString().trim())
                    .putString("slack_channel", channelField.getText().toString().trim())
                    .putString("hermes_target", hermesTargetField.getText().toString().trim())
                    .putString("boris_target", borisTargetField.getText().toString().trim())
                    .commit();
            if (!settingsSaved) throw new IllegalStateException("Settings could not be written to device storage.");
            boolean hasApiKey = !secrets.get("openrouter_key").isEmpty();
            apiKeyField.setText("");
            setStatus(hasApiKey
                    ? "Settings saved. OpenRouter key is encrypted and verified on this phone."
                    : "Settings saved, but no OpenRouter key is stored yet.");
        } catch (Exception error) {
            setStatus("Could not save settings: " + error.getMessage());
        }
    }

    private void connectSlackBot() {
        String token = slackBotTokenField.getText().toString().trim();
        if (token.isEmpty()) {
            setStatus("Paste Arc's Bot User OAuth Token (xoxb-…) from Slack, then connect.");
            return;
        }
        connectSlackButton.setEnabled(false);
        setStatus("Verifying Arc's Slack bot token…");
        worker.execute(() -> {
            try {
                JSONObject identity = slack.connectWithBotToken(token);
                runOnUiThread(() -> {
                    slackBotTokenField.setText("");
                    connectSlackButton.setEnabled(true);
                    setStatus("Slack connected as Arc bot. Token saved encrypted on this phone.");
                });
            } catch (Exception error) {
                runOnUiThread(() -> {
                    connectSlackButton.setEnabled(true);
                    setStatus(error.getMessage() == null ? "Could not connect Arc's Slack bot." : error.getMessage());
                });
            }
        });
    }

    private void beginSlackLogin() {
        saveSettings();
        String clientId = prefs.getString("slack_client_id", "");
        if (clientId.isEmpty()) { setStatus("Enter the Slack mobile OAuth client ID first."); return; }
        try {
            String verifier = Crypto.randomVerifier();
            byte[] nonce = new byte[24];
            new SecureRandom().nextBytes(nonce);
            String state = android.util.Base64.encodeToString(nonce,
                    android.util.Base64.URL_SAFE | android.util.Base64.NO_WRAP | android.util.Base64.NO_PADDING);
            secrets.put("slack_oauth_verifier", verifier);
            prefs.edit().putString("slack_oauth_state", state).apply();
            startActivity(new Intent(Intent.ACTION_VIEW, android.net.Uri.parse(slack.authorizationUrl(clientId, verifier, state))));
        } catch (Exception error) { setStatus("Could not start Slack sign-in: " + error.getMessage()); }
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleSlackCallback(intent);
    }

    private void handleSlackCallback(Intent intent) {
        if (intent == null || intent.getData() == null) return;
        android.net.Uri callback = intent.getData();
        android.net.Uri redirect = android.net.Uri.parse(SlackClient.REDIRECT_URI);
        if (!redirect.getScheme().equals(callback.getScheme()) || !redirect.getHost().equals(callback.getHost())) return;
        String code = callback.getQueryParameter("code");
        String receivedState = callback.getQueryParameter("state");
        String expectedState = prefs.getString("slack_oauth_state", "");
        final String verifier;
        try { verifier = secrets.get("slack_oauth_verifier"); }
        catch (Exception error) { setStatus("Could not restore Slack sign-in state."); return; }
        if (code == null || expectedState.isEmpty() || !expectedState.equals(receivedState)) {
            setStatus("Slack sign-in was cancelled or did not pass state validation.");
            return;
        }
        setStatus("Finishing Slack sign-in…");
        worker.execute(() -> {
            try {
                slack.exchangeCode(prefs.getString("slack_client_id", ""), code, verifier);
                secrets.remove("slack_oauth_verifier");
                prefs.edit().remove("slack_oauth_state").apply();
                runOnUiThread(() -> setStatus("Slack connected as Arc. Your bot token is encrypted on this phone."));
            } catch (Exception error) { runOnUiThread(() -> setStatus("Slack sign-in failed: " + error.getMessage())); }
        });
    }

    private void submitQuestion() {
        String prompt = questionField.getText().toString().trim();
        if (prompt.isEmpty()) return;
        questionField.setText("");
        addMessageBubble("user", prompt);
        sendButton.setEnabled(false);
        micButton.setEnabled(false);
        int route = selectedRoute < 0 ? detectRoute(prompt) : selectedRoute;
        String routeKey = routeKey(route);
        worker.execute(() -> {
            try {
                ChatMemoryStore.Turn turn = memory.beginTurn(prompt, routeKey, System.currentTimeMillis());
                ChatMemoryStore.ContextSnapshot context = memory.buildContext(turn, prompt);
                if (turn.isNewSession()) {
                    runOnUiThread(() -> {
                        transcript.removeAllViews();
                        addMessageBubble("user", prompt);
                    });
                }
                runOnUiThread(() -> setStatus((route == 0
                        ? "Asking OpenRouter…" : "Sending to Slack and waiting for a reply…")
                        + (context.getRecalledTurnCount() > 0
                        ? " Using " + context.getRecalledTurnCount() + " recalled exchanges." : "")));
                final String reply;
                if (route == 0) reply = askOpenRouter(prompt, context);
                else reply = askSlack(prompt, route);
                memory.completeTurn(turn, reply, System.currentTimeMillis());
                runOnUiThread(() -> {
                    addMessageBubble("assistant", reply);
                    setStatus("Ready");
                    sendButton.setEnabled(true);
                    micButton.setEnabled(true);
                    speak(reply);
                });
            } catch (Exception error) {
                runOnUiThread(() -> {
                    setStatus(error.getMessage() == null ? "Request failed." : error.getMessage());
                    sendButton.setEnabled(true);
                    micButton.setEnabled(true);
                });
            }
        });
        setStatus(route == 0 ? "Asking OpenRouter…" : "Sending to Slack and waiting for a reply…");
    }

    private String routeKey(int route) {
        if (route == 1) return "hermes-slack";
        if (route == 2) return "boris-slack";
        if (route == 3) return "hermes-and-boris-slack";
        return "openrouter";
    }

    private int detectRoute(String prompt) {
        String text = prompt == null ? "" : prompt.toLowerCase(Locale.ROOT);
        boolean hasAction = text.matches("(?s).*\\b(send|message|tell|ask|notify|ping|instruct|post|share)\\b.*");
        if (!hasAction) return 0;

        boolean mentionsSlack = text.matches("(?s).*\\b(slack|hermes|boris)\\b.*")
                || text.matches("(?s).*\\bkenz\\b.*")
                || containsTargetWord(text, prefs.getString("hermes_target", "Muhammed Kenz"))
                || containsTargetWord(text, prefs.getString("boris_target", "muhammedkenz2020-boris"));
        if (!mentionsSlack) return 0;

        boolean hermes = text.matches("(?s).*\\bhermes\\b.*")
                || text.matches("(?s).*\\bkenz\\b.*")
                || containsTargetWord(text, prefs.getString("hermes_target", "Muhammed Kenz"));
        boolean boris = text.matches("(?s).*\\bboris\\b.*")
                || containsTargetWord(text, prefs.getString("boris_target", "muhammedkenz2020-boris"));
        if (hermes && boris) return 3;
        if (hermes) return 1;
        if (boris) return 2;
        return 3;
    }

    private static boolean containsTargetWord(String prompt, String target) {
        String normalizedTarget = target == null ? "" : target.toLowerCase(Locale.ROOT).replaceFirst("^@", "").trim();
        if (normalizedTarget.isEmpty()) return false;
        if (prompt.contains(normalizedTarget)) return true;
        for (String word : normalizedTarget.split("[^a-z0-9]+")) {
            if (word.length() >= 4 && prompt.matches("(?s).*\\b" + java.util.regex.Pattern.quote(word) + "\\b.*")) return true;
        }
        return false;
    }

    private String askOpenRouter(String prompt, ChatMemoryStore.ContextSnapshot context) throws Exception {
        String key = secrets.get("openrouter_key");
        String model = prefs.getString("model", "nvidia/nemotron-3-ultra-550b-a55b:free");
        if (key.isEmpty()) throw new IllegalStateException("Enter your OpenRouter API key in setup and save it once.");
        if (model.trim().isEmpty()) throw new IllegalStateException("Enter an OpenRouter model ID.");
        return OpenRouterClient.ask(key, model, prompt, context);
    }

    private String askSlack(String prompt, int route) throws Exception {
        String channel = prefs.getString("slack_channel", "").trim();
        String hermes = prefs.getString("hermes_target", "Muhammed Kenz").trim();
        String boris = prefs.getString("boris_target", "muhammedkenz2020-boris").trim();
        if (channel.isEmpty()) throw new IllegalStateException("Save the Slack bridge channel ID first.");
        Set<String> expected = new LinkedHashSet<>();
        Set<String> targets = new LinkedHashSet<>();
        if (route == 1) {
            if (hermes.isEmpty()) throw new IllegalStateException("Enter Hermes's Slack name.");
            targets.add(hermes);
        }
        else if (route == 2) {
            if (boris.isEmpty()) throw new IllegalStateException("Enter Boris's Slack username.");
            targets.add(boris);
        }
        else {
            if (hermes.isEmpty() || boris.isEmpty()) throw new IllegalStateException("Enter both Hermes's Slack name and Boris's Slack username.");
            targets.add(hermes);
            targets.add(boris);
        }
        expected.addAll(slack.resolveMemberIds(targets).values());
        String message = extractSlackMessage(prompt, targets);
        String rootTs = slack.postQuestion(channel, expected, message);
        List<String> answers;
        try {
            answers = slack.waitForReplies(channel, rootTs, expected, 90000, null);
        } catch (Exception error) {
            String detail = error.getMessage() == null ? "Slack replies could not be loaded." : error.getMessage();
            return "Sent to Slack as Arc, but couldn't check for replies: " + detail;
        }
        StringBuilder result = new StringBuilder();
        for (int i = 0; i < answers.size(); i++) {
            if (result.length() > 0) result.append("\n\n");
            result.append(answers.get(i));
        }
        return result.toString();
    }

    private String extractSlackMessage(String request, Set<String> targets) {
        String message = request == null ? "" : request.trim();
        message = message.replaceFirst("(?i)^\\s*(?:please\\s+)?(?:send|message|tell|ask|notify|ping|instruct|post|share)\\s+", "");
        LinkedHashSet<String> aliases = new LinkedHashSet<>();
        for (String target : targets) {
            if (target == null || target.trim().isEmpty()) continue;
            String normalized = target.trim().replaceFirst("^@", "");
            aliases.add(normalized);
            for (String word : normalized.split("[^A-Za-z0-9]+")) {
                if (word.length() >= 4) aliases.add(word);
            }
            if (target.equalsIgnoreCase(prefs.getString("hermes_target", "Hermes"))) {
                aliases.add("Hermes");
                aliases.add("Muhammed Kenz");
                aliases.add("Kenz");
            }
            if (target.equalsIgnoreCase(prefs.getString("boris_target", "muhammedkenz2020-boris"))) aliases.add("Boris");
        }
        List<String> orderedAliases = new java.util.ArrayList<>(aliases);
        orderedAliases.sort((left, right) -> Integer.compare(right.length(), left.length()));
        for (String alias : orderedAliases) {
            String quoted = java.util.regex.Pattern.quote(alias);
            message = message.replaceFirst("(?i)^\\s*@?" + quoted + "\\b\\s*(?:to\\s+|[:,-]\\s*)?", "");
        }
        message = message.replaceFirst("(?i)\\s+(?:in|on)\\s+slack\\s*$", "");
        for (String alias : orderedAliases) {
            String quoted = java.util.regex.Pattern.quote(alias);
            message = message.replaceFirst("(?i)\\s+(?:to|for)\\s+@?" + quoted + "\\b\\s*$", "");
        }
        message = message.replaceFirst("(?i)^\\s*(?:in|on)\\s+slack\\s+", "");
        message = message.trim().replaceAll("^[,:;\\s]+|[,:;\\s]+$", "");
        return message.isEmpty() ? request.trim() : message;
    }

    private void startSpeechInput() {
        if (!SpeechRecognizer.isRecognitionAvailable(this)) { setStatus("Speech recognition is unavailable on this phone."); return; }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            speechPermissionPending = true;
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQUEST_AUDIO);
            return;
        }
        if (android.os.Build.VERSION.SDK_INT >= 31 && !bluetoothPermissionDenied
                && checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.BLUETOOTH_CONNECT}, REQUEST_BLUETOOTH);
            return;
        }
        try {
            routeToBluetoothIfAvailable();
            if (speech != null) { speech.destroy(); speech = null; }
            speech = SpeechRecognizer.createSpeechRecognizer(this);
            speech.setRecognitionListener(new RecognitionListener() {
                @Override public void onReadyForSpeech(Bundle params) { setStatus("Listening…"); }
                @Override public void onBeginningOfSpeech() { }
                @Override public void onRmsChanged(float rmsdB) { }
                @Override public void onBufferReceived(byte[] buffer) { }
                @Override public void onEndOfSpeech() { setStatus("Thinking…"); }
                @Override public void onError(int error) { setStatus("Speech recognition stopped (" + error + "). Try again."); }
                @Override public void onResults(Bundle results) {
                    List<String> values = results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
                    if (values != null && !values.isEmpty()) {
                        questionField.setText(values.get(0));
                        submitQuestion();
                    } else setStatus("I didn't catch that. Try again.");
                }
                @Override public void onPartialResults(Bundle partialResults) { }
                @Override public void onEvent(int eventType, Bundle params) { }
            });
            Intent intent = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault());
            intent.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, false);
            speech.startListening(intent);
        } catch (Exception error) { setStatus("Could not start speech input: " + error.getMessage()); }
    }

    private void routeToBluetoothIfAvailable() {
        if (android.os.Build.VERSION.SDK_INT < 31 || checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) return;
        AudioManager audio = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
        if (audio == null) return;
        audio.setMode(AudioManager.MODE_IN_COMMUNICATION);
        for (AudioDeviceInfo device : audio.getAvailableCommunicationDevices()) {
            int type = device.getType();
            if (type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || type == AudioDeviceInfo.TYPE_BLE_HEADSET) {
                audio.setCommunicationDevice(device);
                return;
            }
        }
    }

    @Override public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQUEST_BLUETOOTH) {
            if (grantResults.length > 0 && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
                startSpeechInput();
            } else {
                bluetoothPermissionDenied = true;
                setStatus("Bluetooth access denied; trying the phone microphone.");
                startSpeechInput();
            }
            return;
        }
        if (requestCode == REQUEST_AUDIO && grantResults.length > 0 && grantResults[0] == PackageManager.PERMISSION_GRANTED && speechPermissionPending) {
            speechPermissionPending = false;
            startSpeechInput();
        } else if (requestCode == REQUEST_AUDIO) {
            speechPermissionPending = false;
            setStatus("Microphone permission is needed for voice questions.");
        }
    }

    private void speak(String text) {
        if (tts != null) {
            routeToBluetoothIfAvailable();
            String spoken = text.replaceAll("\\[([^]]+)]\\((https?://[^)]+)\\)", "$1")
                    .replaceAll("https?://\\S+", "");
            tts.speak(spoken, TextToSpeech.QUEUE_FLUSH, null, "horizon-answer");
        }
    }

    private void setStatus(String value) {
        if (status != null) status.setText(value);
    }

    @Override public void onInit(int result) {
        if (result == TextToSpeech.SUCCESS && tts != null) tts.setLanguage(Locale.getDefault());
    }

    @Override protected void onDestroy() {
        if (speech != null) speech.destroy();
        if (tts != null) { tts.stop(); tts.shutdown(); }
        worker.shutdownNow();
        if (memory != null) memory.close();
        super.onDestroy();
    }
}
