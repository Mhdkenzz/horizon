package dev.horizon.voice;

import android.annotation.SuppressLint;
import android.Manifest;
import android.app.Activity;
import android.app.NotificationManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Insets;
import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.os.Bundle;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;

import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import android.text.InputType;
import android.text.util.Linkify;
import android.view.Gravity;
import android.view.WindowInsets;
import android.view.Window;
import android.view.View;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import android.text.method.LinkMovementMethod;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public final class MainActivity extends Activity implements TextToSpeech.OnInitListener {
    private static final int REQUEST_AUDIO = 41;
    private static final int REQUEST_BLUETOOTH = 42;
    private static final int REQUEST_WAKE_PERMISSIONS = 43;
    private static final int REQUEST_TASK_NOTIFICATIONS = 44;
    public static final String EXTRA_WAKE_WORD_TRIGGERED = "wake_word_triggered";
    public static final String EXTRA_WAKE_GREETING_SPOKEN = "wake_greeting_spoken";
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private SharedPreferences prefs;
    private SecretStore secrets;
    private ChatMemoryStore memory;
    private TextToSpeech tts;
    private SpeechRecognizer speech;
    private TextView status;
    private TextView titleView;
    private Button settingsButton;
    private LinearLayout transcript;
    private LinearLayout page;
    private LinearLayout composer;
    private View emptyState;
    private EditText apiKeyField;
    private EditText modelField;
    private EditText hermesBaseField;
    private EditText hermesTokenField;
    private EditText questionField;
    private ScrollView setupPanel;
    private ScrollView conversationScroll;
    private LinearLayout activityCard;
    private TextView taskRows;
    private Button cancelTask;
    private List<ChatMemoryStore.Message> rendered = new ArrayList<>();
    private UiPalette ui;
    private boolean settingsOpen;
    private boolean tabletLayout;

    private Button sendButton;
    private Button micButton;
    private Button wakeWordButton;

    private boolean speechPermissionPending;

    private boolean wakeGreetingPending;
    private boolean wakeReceiverRegistered;
    private boolean wakeSpeechPending;
    private boolean activityResumed;
    private boolean ttsReady;
    private boolean bluetoothPermissionDenied;
    private AudioManager speechAudio;
    private int previousAudioMode;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final BroadcastReceiver taskReceiver = new BroadcastReceiver() {
        @Override public void onReceive(Context context, Intent intent) {
            updateTaskUi();
            restoreLatestConversation();
            if (!ArcTaskService.isActive()) resumeWakeWordIfEnabled();
        }
    };
    private final BroadcastReceiver wakeWordReceiver = new BroadcastReceiver() {
        @Override public void onReceive(Context context, Intent intent) {
            String action = intent == null ? null : intent.getAction();
            if (WakeWordService.ACTION_WAKE_DETECTED.equals(action)) {
                NotificationManager notifications = getSystemService(NotificationManager.class);
                if (notifications != null) notifications.cancel(411);
                if (intent.getBooleanExtra(EXTRA_WAKE_GREETING_SPOKEN, false)) {
                    listenAfterWakeGreeting();
                } else {
                    greetAndListen();
                }
            } else if (WakeWordService.ACTION_LISTENING_ERROR.equals(action)) {
                prefs.edit().putBoolean("wake_enabled", false).apply();
                updateWakeWordButton();
                setStatus(intent == null ? "Arc's wake-word listener stopped." :
                        intent.getStringExtra("message"));
            }
        }
    };

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE
                | WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_HIDDEN);
        ui = new UiPalette(this);
        styleSystemBars();
        prefs = getSharedPreferences("settings", MODE_PRIVATE);
        memory = new ChatMemoryStore(this);
        try {
            secrets = new SecretStore(this);
        } catch (Exception error) {
            Toast.makeText(this, "Secure storage could not start.", Toast.LENGTH_LONG).show();
        }
        tts = new TextToSpeech(this, this);
        buildUi();
        handleWakeIntent(getIntent());
    }

    private void buildUi() {
        tabletLayout = getResources().getConfiguration().screenWidthDp >= 600;
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(ui.surface);
        page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(dp(16), dp(8), dp(16), dp(8));
        page.setBackgroundColor(ui.surface);
        int contentWidth = tabletLayout
                ? dp(Math.min(getResources().getConfiguration().screenWidthDp, 840)) : -1;
        FrameLayout.LayoutParams pageParams = new FrameLayout.LayoutParams(
                contentWidth, -1, Gravity.CENTER);
        root.addView(page, pageParams);

        LinearLayout header = new LinearLayout(this);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);
        titleView = new TextView(this);
        titleView.setText("Arc");
        titleView.setTextSize(24);
        titleView.setTextColor(ui.onSurface);
        titleView.setTypeface(null, android.graphics.Typeface.BOLD);
        header.addView(titleView, new LinearLayout.LayoutParams(0, -2, 1));
        settingsButton = button("Settings");
        settingsButton.setId(R.id.setup_toggle);
        settingsButton.setMinHeight(dp(48));
        settingsButton.setMinWidth(dp(88));
        settingsButton.setBackground(rippleBackground(ui.secondaryContainer, 24));
        settingsButton.setTextColor(ui.onSecondaryContainer);
        header.addView(settingsButton);
        page.addView(header, new LinearLayout.LayoutParams(-1, dp(48)));

        setupPanel = new ScrollView(this);
        setupPanel.setId(R.id.setup_panel);
        setupPanel.setFillViewport(true);
        setupPanel.setBackgroundColor(ui.surface);
        setupPanel.setVisibility(View.GONE);
        LinearLayout setupContent = new LinearLayout(this);
        setupContent.setOrientation(LinearLayout.VERTICAL);
        int settingsWidth = tabletLayout
                ? dp(Math.min(getResources().getConfiguration().screenWidthDp, 640)) : -1;
        FrameLayout.LayoutParams setupContentParams = new FrameLayout.LayoutParams(
                settingsWidth, -2, Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        setupContent.setLayoutParams(setupContentParams);
        setupContent.setPadding(dp(4), dp(16), dp(4), dp(24));
        TextView settingsTitle = section("Connections and setup");
        setupContent.addView(settingsTitle);
        apiKeyField = field("OpenRouter API key (saved encrypted on this phone)", true);
        setupContent.addView(apiKeyField);
        modelField = field("OpenRouter model", false);
        modelField.setText(prefs.getString("model", "nvidia/nemotron-3-ultra-550b-a55b:free"));
        setupContent.addView(modelField);
        setupContent.addView(section("Hermes desktop"));
        hermesBaseField = field("Private Hermes gateway HTTPS URL", false);
        hermesBaseField.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        hermesBaseField.setText(prefs.getString("hermes_api_base", ""));
        setupContent.addView(hermesBaseField);
        hermesTokenField = field("Hermes gateway token (leave blank to keep saved)", true);
        hermesTokenField.setId(R.id.hermes_api_token);
        setupContent.addView(hermesTokenField);
        TextView connectionsHint = new TextView(this);
        connectionsHint.setTextColor(ui.onSurfaceVariant);
        connectionsHint.setText("Hermes handles work on the laptop. Boris handles cloud lookups, calendar and inboxes with read-only access to personal accounts.");
        connectionsHint.setPadding(dp(4), dp(4), dp(4), dp(12));
        setupContent.addView(connectionsHint);

        Button save = button("Save settings");
        stylePrimaryButton(save);
        save.setOnClickListener(v -> saveSettings());
        setupContent.addView(save);

        setupPanel.addView(setupContent);
        LinearLayout.LayoutParams setupParams = new LinearLayout.LayoutParams(-1, 0, 1f);
        page.addView(setupPanel, setupParams);
        settingsButton.setOnClickListener(v -> setSettingsOpen(!settingsOpen));

        conversationScroll = new ScrollView(this);
        conversationScroll.setFillViewport(true);
        conversationScroll.setClipToPadding(false);
        conversationScroll.setVerticalScrollBarEnabled(false);
        transcript = new LinearLayout(this);
        transcript.setOrientation(LinearLayout.VERTICAL);
        transcript.setPadding(dp(2), dp(12), dp(2), dp(16));
        emptyState = createEmptyState();
        transcript.addView(emptyState, new LinearLayout.LayoutParams(-1, -1));
        conversationScroll.addView(transcript);
        page.addView(conversationScroll, new LinearLayout.LayoutParams(-1, 0, 1));

        status = new TextView(this);
        status.setTextColor(ui.onSurfaceVariant);
        status.setTextSize(12);
        status.setMaxLines(2);
        status.setEllipsize(android.text.TextUtils.TruncateAt.END);
        status.setPadding(dp(4), dp(8), dp(4), dp(4));
        status.setText("Ready");
        page.addView(status);

        activityCard = new LinearLayout(this);
        activityCard.setId(R.id.arc_task_activity);
        activityCard.setGravity(Gravity.CENTER_VERTICAL);
        activityCard.setBackground(roundedBackground(ui.secondaryContainer, 16));
        activityCard.setPadding(dp(12), dp(4), dp(4), dp(4));
        activityCard.setVisibility(View.GONE);
        taskRows = new TextView(this);
        taskRows.setTextColor(ui.onSecondaryContainer);
        taskRows.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        activityCard.addView(taskRows, new LinearLayout.LayoutParams(0, -2, 1));
        cancelTask = button("Cancel");
        cancelTask.setContentDescription("Cancel Arc task");
        cancelTask.setOnClickListener(v -> {
            cancelTask.setEnabled(false);
            ArcTaskService.cancel(this);
        });
        activityCard.addView(cancelTask, new LinearLayout.LayoutParams(-2, dp(48)));
        page.addView(activityCard, new LinearLayout.LayoutParams(-1, -2));

        wakeWordButton = button("Wake");
        wakeWordButton.setId(R.id.wake_word_toggle);
        wakeWordButton.setContentDescription(prefs.getBoolean("wake_enabled", false)
                ? "Stop listening for Arc" : "Start listening for Arc");
        wakeWordButton.setTextSize(12);
        wakeWordButton.setPadding(0, 0, 0, 0);
        wakeWordButton.setMinWidth(dp(48));
        wakeWordButton.setMinHeight(dp(48));
        wakeWordButton.setBackground(roundedBackground(ui.surfaceContainer, 24));
        wakeWordButton.setTextColor(ui.onSurfaceVariant);
        wakeWordButton.setOnClickListener(v -> toggleWakeWord());
        updateWakeWordButton();

        composer = new LinearLayout(this);
        composer.setId(R.id.composer);
        composer.setOrientation(LinearLayout.HORIZONTAL);
        composer.setGravity(Gravity.CENTER_VERTICAL);
        composer.setPadding(0, dp(4), 0, dp(4));
        questionField = field("Message Arc…", false);
        questionField.setMinLines(1);
        questionField.setMaxLines(4);
        questionField.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE | InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        questionField.setImeOptions(EditorInfo.IME_ACTION_SEND);
        questionField.setBackground(roundedBackground(ui.surfaceContainer, 24));
        questionField.setPadding(dp(16), dp(12), dp(16), dp(12));
        questionField.setTextSize(16);
        questionField.setMinHeight(dp(52));
        questionField.setId(R.id.message_input);
        LinearLayout.LayoutParams composerFieldParams = new LinearLayout.LayoutParams(0, -2, 1);
        composerFieldParams.rightMargin = dp(6);
        composer.addView(questionField, composerFieldParams);
        LinearLayout.LayoutParams wakeParams = new LinearLayout.LayoutParams(dp(56), dp(48));
        wakeParams.rightMargin = dp(8);
        composer.addView(wakeWordButton, wakeParams);
        micButton = button("");
        micButton.setContentDescription("Speak");
        micButton.setId(R.id.mic_button);
        micButton.setBackground(roundedBackground(ui.secondaryContainer, 24));
        micButton.setTextColor(ui.onSecondaryContainer);
        micButton.setMinWidth(dp(48));
        micButton.setMinHeight(dp(48));
        micButton.setPadding(0, 0, 0, 0);
        android.graphics.drawable.Drawable micIcon = getDrawable(R.drawable.ic_mic);
        if (micIcon != null) micIcon.setTint(ui.onSecondaryContainer);
        micButton.setCompoundDrawablesWithIntrinsicBounds(micIcon, null, null, null);
        sendButton = button("");
        sendButton.setId(R.id.send_button);
        sendButton.setContentDescription("Send message");
        sendButton.setMinWidth(dp(48));
        sendButton.setMinHeight(dp(48));
        sendButton.setPadding(0, 0, 0, 0);
        stylePrimaryButton(sendButton);
        android.graphics.drawable.Drawable sendIcon = getDrawable(R.drawable.ic_send);
        if (sendIcon != null) sendIcon.setTint(ui.onPrimary);
        sendButton.setCompoundDrawablesWithIntrinsicBounds(sendIcon, null, null, null);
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
        if (Build.VERSION.SDK_INT >= 30) {
            Window window = getWindow();
            window.setDecorFitsSystemWindows(false);
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                Insets bars = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout());
                Insets ime = insets.getInsets(WindowInsets.Type.ime());
                page.setPadding(dp(16) + bars.left, dp(8) + bars.top, dp(16) + bars.right,
                        dp(8) + Math.max(bars.bottom, ime.bottom));
                return insets;
            });
        } else {
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                page.setPadding(dp(16) + insets.getSystemWindowInsetLeft(),
                        dp(8) + insets.getSystemWindowInsetTop(),
                        dp(16) + insets.getSystemWindowInsetRight(),
                        dp(8) + insets.getSystemWindowInsetBottom());
                return insets;
            });
        }
        setContentView(root);
        root.requestApplyInsets();
    }

    private void restoreLatestConversation() {
        worker.execute(() -> {
            try {
                List<ChatMemoryStore.Message> saved = memory.getArcMessages();
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    int start = 0;
                    while (start < rendered.size() && start < saved.size()) {
                        ChatMemoryStore.Message a = rendered.get(start), b = saved.get(start);
                        if (!a.getTurnId().equals(b.getTurnId()) || !a.getRole().equals(b.getRole())
                                || !a.getContent().equals(b.getContent())) break;
                        start++;
                    }
                    if (start < rendered.size()) {
                        transcript.removeAllViews();
                        start = 0;
                    }
                    for (int i = start; i < saved.size(); i++) {
                        ChatMemoryStore.Message message = saved.get(i);
                        addMessageBubble(message.getRole(), message.getContent(), !rendered.isEmpty() && i == saved.size() - 1);
                    }
                    rendered = saved;
                    if (start < saved.size()) {
                        conversationScroll.post(() -> conversationScroll.smoothScrollTo(0, transcript.getHeight()));
                    }
                });
            } catch (Exception error) {
                runOnUiThread(() -> setStatus("Local chat memory could not be loaded."));
            }
        });
    }

    private void updateTaskUi() {
        boolean busy = ArcTaskService.isActive();
        sendButton.setEnabled(!busy);
        micButton.setEnabled(!busy);
        wakeWordButton.setEnabled(!busy);
        SharedPreferences journal = ArcTaskService.journal(this);
        StringBuilder summary = new StringBuilder();
        boolean running = false;
        boolean canCancel = false;
        if (busy && journal.getBoolean("in_flight", false)) {
            try {
                JSONArray rows = new JSONArray(journal.getString("rows", "[]"));
                for (int i = 0; i < rows.length(); i++) {
                    JSONObject row = rows.getJSONObject(i);
                    ArcOrchestrator.State state = ArcOrchestrator.State.valueOf(row.getString("state"));
                    running |= !state.terminal();
                    canCancel |= state == ArcOrchestrator.State.QUEUED || state == ArcOrchestrator.State.ACCEPTED
                            || state == ArcOrchestrator.State.RUNNING;
                    if (summary.length() > 0) summary.append('\n');
                    summary.append(row.getString("agent")).append(" · ")
                            .append(state.name().toLowerCase(Locale.ROOT).replace('_', ' '));
                }
            } catch (Exception ignored) { /* The conversation remains usable if the journal is unreadable. */ }
        }
        taskRows.setText(summary);
        activityCard.setVisibility(!settingsOpen && running ? View.VISIBLE : View.GONE);
        cancelTask.setEnabled(canCancel);
        setStatus(busy ? (running ? "Working on your request" : "Arc is responding…") :
                journal.getBoolean("in_flight", false) ? "Arc was interrupted. Check the laptop before retrying a desktop request."
                : journal.getBoolean("service_failed", false) ? "Android couldn't start Arc's task. Please try again." : "Ready");
    }

    private TextView section(String value) {
        TextView text = new TextView(this);
        text.setText(value);
        text.setTextColor(ui.onSurface);
        text.setTextSize(22);
        text.setTypeface(null, android.graphics.Typeface.BOLD);
        text.setPadding(0, dp(8), 0, dp(12));
        return text;
    }

    private GradientDrawable drawable(int color, int radiusDp) {
        GradientDrawable background = new GradientDrawable();
        background.setColor(color);
        background.setCornerRadius(dp(radiusDp));
        return background;
    }

    private GradientDrawable roundedBackground(int color, int radiusDp) {
        return drawable(color, radiusDp);
    }

    private RippleDrawable rippleBackground(int color, int radiusDp) {
        GradientDrawable shape = roundedBackground(color, radiusDp);
        GradientDrawable mask = roundedBackground(Color.WHITE, radiusDp);
        return new RippleDrawable(ColorStateList.valueOf(ui.ripple), shape, mask);
    }

    private void stylePrimaryButton(Button target) {
        target.setMinHeight(dp(48));
        target.setTextColor(ui.onPrimary);
        target.setBackground(rippleBackground(ui.primary, 24));
    }

    private void styleSystemBars() {
        Window window = getWindow();
        if (Build.VERSION.SDK_INT >= 30) {
            window.setStatusBarColor(Color.TRANSPARENT);
            window.setNavigationBarColor(Color.TRANSPARENT);
            window.setDecorFitsSystemWindows(false);
            if (Build.VERSION.SDK_INT >= 29) window.setNavigationBarContrastEnforced(false);
            window.getDecorView().setSystemUiVisibility(ui.dark
                    ? 0 : View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR);
        } else {
            window.setStatusBarColor(ui.surface);
            window.setNavigationBarColor(ui.surface);
            window.getDecorView().setSystemUiVisibility(ui.dark
                    ? 0 : View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR);
        }
    }

    private void setSettingsOpen(boolean open) {
        if (settingsOpen == open) return;
        settingsOpen = open;
        setupPanel.setVisibility(open ? View.VISIBLE : View.GONE);
        conversationScroll.setVisibility(open ? View.GONE : View.VISIBLE);
        status.setVisibility(open ? View.GONE : View.VISIBLE);
        composer.setVisibility(open ? View.GONE : View.VISIBLE);
        titleView.setText(open ? "Settings" : "Arc");
        settingsButton.setText(open ? "Back" : "Settings");
        updateTaskUi();
        if (open) {
            android.view.inputmethod.InputMethodManager keyboard =
                    (android.view.inputmethod.InputMethodManager) getSystemService(INPUT_METHOD_SERVICE);
            if (keyboard != null) keyboard.hideSoftInputFromWindow(questionField.getWindowToken(), 0);
            setupPanel.setAlpha(0f);
            setupPanel.animate().alpha(1f).setDuration(160).start();
        }
    }

    @Override public void onBackPressed() {
        if (settingsOpen) {
            setSettingsOpen(false);
            return;
        }
        super.onBackPressed();
    }

    private View createEmptyState() {
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setGravity(Gravity.CENTER);
        content.setPadding(dp(28), dp(16), dp(28), dp(24));

        TextView greeting = new TextView(this);
        greeting.setText("Ready when you are.");
        greeting.setTextColor(ui.onSurface);
        greeting.setTextSize(28);
        greeting.setTypeface(null, android.graphics.Typeface.BOLD);
        greeting.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams greetingParams = new LinearLayout.LayoutParams(-2, -2);
        content.addView(greeting, greetingParams);

        TextView hint = new TextView(this);
        hint.setText("Type or speak to Arc.");
        hint.setTextColor(ui.onSurfaceVariant);
        hint.setTextSize(15);
        hint.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams hintParams = new LinearLayout.LayoutParams(-2, -2);
        hintParams.topMargin = dp(10);
        content.addView(hint, hintParams);
        return content;
    }

    private void addMessageBubble(String role, String content, boolean animate) {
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
        speaker.setTextColor(fromUser ? ui.primary : ui.onSurfaceVariant);
        speaker.setTextSize(12);
        speaker.setTypeface(null, android.graphics.Typeface.BOLD);
        speaker.setPadding(dp(4), 0, dp(4), dp(4));
        row.addView(speaker);

        TextView bubble = new TextView(this);
        bubble.setText(content);
        bubble.setTextColor(fromUser ? ui.onPrimaryContainer : ui.onSecondaryContainer);
        bubble.setTextSize(16);
        bubble.setPadding(dp(14), dp(10), dp(14), dp(10));
        bubble.setBackground(roundedBackground(
                fromUser ? ui.primaryContainer : ui.secondaryContainer, 20));
        bubble.setMaxWidth(dp(tabletLayout ? 680 : 360));
        bubble.setTextIsSelectable(true);
        Linkify.addLinks(bubble, Linkify.WEB_URLS | Linkify.EMAIL_ADDRESSES);
        bubble.setMovementMethod(LinkMovementMethod.getInstance());
        LinearLayout.LayoutParams bubbleParams = new LinearLayout.LayoutParams(-2, -2);
        bubbleParams.leftMargin = fromUser ? dp(40) : 0;
        bubbleParams.rightMargin = fromUser ? 0 : dp(40);
        row.addView(bubble, bubbleParams);
        if (animate) {
            row.setAlpha(0f);
            row.setTranslationY(dp(6));
            row.animate().alpha(1f).translationY(0f).setDuration(140).start();
        }
        if (animate && conversationScroll != null) {
            conversationScroll.post(() -> conversationScroll.smoothScrollTo(0, transcript.getHeight()));
        }
    }

    private EditText field(String hint, boolean password) {
        EditText input = new EditText(this);
        input.setSingleLine(!hint.contains("channel ID") && !hint.contains("member ID"));
        input.setHint(hint);
        input.setTextColor(ui.onSurface);
        input.setHintTextColor(ui.onSurfaceVariant);
        input.setTextSize(16);
        input.setPadding(dp(16), dp(12), dp(16), dp(12));
        input.setMinHeight(dp(52));
        input.setBackground(roundedBackground(ui.surfaceContainer, 12));
        if (password) {
            input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
            input.setSaveEnabled(false);
            input.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        }
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-1, -2);
        params.bottomMargin = dp(9);
        input.setLayoutParams(params);
        return input;
    }

    private Button button(String label) {
        Button button = new Button(this);
        button.setText(label);
        button.setTransformationMethod(null);
        button.setAllCaps(false);
        button.setTextSize(14);
        button.setMinHeight(dp(48));
        button.setTextColor(ui.onSurface);
        button.setBackground(rippleBackground(ui.surfaceContainer, 20));
        return button;
    }

    private int dp(int value) { return (int) (value * getResources().getDisplayMetrics().density); }

    private void saveSettings() {
        try {
            String base = hermesBaseField.getText().toString().trim();
            String token = hermesTokenField.getText().toString().trim();
            String oldBase = prefs.getString("hermes_api_base", "");
            if (!base.isEmpty() && !HermesTaskClient.validBase(base)) {
                Toast.makeText(this, "Enter a private HTTPS gateway URL, optionally ending in /p/profile.", Toast.LENGTH_LONG).show();
                return;
            }
            if (!base.isEmpty() && !base.equals(oldBase) && token.isEmpty()) {
                Toast.makeText(this, "Enter the token for the new Hermes gateway.", Toast.LENGTH_LONG).show();
                return;
            }
            String enteredKey = apiKeyField.getText().toString().trim();
            if (!enteredKey.isEmpty()) secrets.put("openrouter_key", enteredKey);
            // Bind the token to its destination even if a preference write fails.
            if (base.isEmpty()) secrets.remove("hermes_connection");
            else if (!token.isEmpty()) secrets.put("hermes_connection", new JSONObject().put("base", base).put("token", token).toString());
            boolean settingsSaved = prefs.edit().putString("model", modelField.getText().toString().trim())
                    .putString("hermes_api_base", base).commit();
            if (!settingsSaved) throw new IllegalStateException("Settings could not be written to device storage.");
            apiKeyField.setText("");
            hermesTokenField.setText("");
            Toast.makeText(this, "Settings saved.", Toast.LENGTH_SHORT).show();
        } catch (Exception error) {
            Toast.makeText(this, "Could not save settings.", Toast.LENGTH_LONG).show();
        }
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleWakeIntent(intent);
    }

    // The pre-33 overload requires our signature permission on both receivers.
    @SuppressLint("UnspecifiedRegisterReceiverFlag")
    @Override protected void onResume() {
        super.onResume();
        IntentFilter filter = new IntentFilter();
        filter.addAction(WakeWordService.ACTION_WAKE_DETECTED);
        filter.addAction(WakeWordService.ACTION_LISTENING_ERROR);
        if (Build.VERSION.SDK_INT >= 33) {
            registerReceiver(wakeWordReceiver, filter, Context.RECEIVER_NOT_EXPORTED);
            registerReceiver(taskReceiver, new IntentFilter(ArcTaskService.CHANGED), Context.RECEIVER_NOT_EXPORTED);
        } else {
            registerReceiver(wakeWordReceiver, filter,
                    "dev.horizon.voice.permission.INTERNAL", null);
            registerReceiver(taskReceiver, new IntentFilter(ArcTaskService.CHANGED),
                    "dev.horizon.voice.permission.INTERNAL", null);
        }
        wakeReceiverRegistered = true;
        activityResumed = true;
        updateTaskUi();
        restoreLatestConversation();
        updateWakeWordButton();
        if (ArcTaskService.isActive()) return;
        if (wakeSpeechPending) {
            wakeSpeechPending = false;
            startSpeechInput();
        } else if (prefs.getBoolean("wake_enabled", false)
                && !prefs.getBoolean("wake_service_active", false)
                && !wakeGreetingPending) {
            startWakeWordService();
        }
    }

    @Override protected void onPause() {
        activityResumed = false;
        if (wakeReceiverRegistered) {
            unregisterReceiver(wakeWordReceiver);
            unregisterReceiver(taskReceiver);
            wakeReceiverRegistered = false;
        }
        super.onPause();
    }

    private void handleWakeIntent(Intent intent) {
        if (intent == null || !intent.getBooleanExtra(EXTRA_WAKE_WORD_TRIGGERED, false)) return;
        boolean greetingSpoken = intent.getBooleanExtra(EXTRA_WAKE_GREETING_SPOKEN, false);
        intent.removeExtra(EXTRA_WAKE_WORD_TRIGGERED);
        intent.removeExtra(EXTRA_WAKE_GREETING_SPOKEN);
        NotificationManager notifications = getSystemService(NotificationManager.class);
        if (notifications != null) notifications.cancel(411);
        if (greetingSpoken) listenAfterWakeGreeting();
        else greetAndListen();
    }

    private void listenAfterWakeGreeting() {
        setStatus("Arc heard you. Listening for your request.");
        if (activityResumed) startSpeechInput();
        else wakeSpeechPending = true;
    }

    private void greetAndListen() {
        wakeGreetingPending = true;
        setStatus("Arc heard you. Say your request after the greeting.");
        speakWakeGreetingWhenReady();
    }

    private void speakWakeGreetingWhenReady() {
        if (!wakeGreetingPending) return;
        if (ttsReady && tts != null) {
            wakeGreetingPending = false;
            routeToBluetoothIfAvailable();
            int result = tts.speak(WakeWordPhrase.GREETING, TextToSpeech.QUEUE_FLUSH,
                    null, "horizon-wake-greeting");
            if (result == TextToSpeech.ERROR) startSpeechInput();
        }
    }

    private void toggleWakeWord() {
        if (prefs.getBoolean("wake_enabled", false)) {
            prefs.edit().putBoolean("wake_enabled", false).apply();
            stopService(new Intent(this, WakeWordService.class));
            updateWakeWordButton();
            setStatus("Arc wake-word listening is off.");
            return;
        }

        List<String> missing = new ArrayList<>();
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.RECORD_AUDIO);
        }
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.POST_NOTIFICATIONS);
        }
        if (!missing.isEmpty()) {
            requestPermissions(missing.toArray(new String[0]), REQUEST_WAKE_PERMISSIONS);
            return;
        }
        startWakeWordService();
    }

    private void startWakeWordService() {
        NotificationManager notifications = getSystemService(NotificationManager.class);
        if (notifications == null || !notifications.areNotificationsEnabled()) {
            prefs.edit().putBoolean("wake_enabled", false).apply();
            updateWakeWordButton();
            setStatus("Enable Arc notifications before turning on wake-word listening.");
            return;
        }
        try {
            prefs.edit().putBoolean("wake_enabled", true).apply();
            Intent start = new Intent(this, WakeWordService.class).setAction(WakeWordService.ACTION_START);
            startForegroundService(start);
            updateWakeWordButton();
            setStatus("Listening locally for Arc. Use the notification to stop.");
        } catch (RuntimeException error) {
            prefs.edit().putBoolean("wake_enabled", false).apply();
            updateWakeWordButton();
            setStatus("Could not start Arc's wake-word listener: " + error.getMessage());
        }
    }

    private void resumeWakeWordIfEnabled() {
        if (ArcTaskService.isActive()) return;
        if (!prefs.getBoolean("wake_enabled", false)) return;
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            prefs.edit().putBoolean("wake_enabled", false).apply();
            updateWakeWordButton();
            setStatus("Microphone permission was removed. Re-enable it to listen for Arc.");
            return;
        }
        if (!activityResumed && !prefs.getBoolean("wake_service_active", false)) return;
        startWakeWordService();
    }

    private void updateWakeWordButton() {
        if (wakeWordButton == null || prefs == null) return;
        boolean enabled = prefs.getBoolean("wake_enabled", false);
        wakeWordButton.setText("Wake");
        wakeWordButton.setContentDescription(enabled
                ? "Stop listening for Arc" : "Start listening for Arc");
        wakeWordButton.setSelected(enabled);
        wakeWordButton.setBackground(rippleBackground(
                enabled ? ui.primaryContainer : ui.surfaceContainer, 24));
        wakeWordButton.setTextColor(enabled ? ui.onPrimaryContainer : ui.onSurfaceVariant);
    }


    private void submitQuestion() {
        if (ArcTaskService.isActive()) return;
        String prompt = questionField.getText().toString().trim();
        if (prompt.isEmpty()) { resumeWakeWordIfEnabled(); return; }
        if (prompt.length() > 12000) { setStatus("Shorten the message to 12,000 characters."); return; }
        if (Build.VERSION.SDK_INT >= 33 && !prefs.getBoolean("asked_task_notifications", false)
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            prefs.edit().putBoolean("asked_task_notifications", true).apply();
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQUEST_TASK_NOTIFICATIONS);
            return;
        }
        if (!ArcTaskService.submit(this, prompt)) {
            setStatus("Could not start Arc. Try again while the app is open.");
            resumeWakeWordIfEnabled();
            return;
        }
        if (prefs.getBoolean("wake_enabled", false)) stopService(new Intent(this, WakeWordService.class));
        questionField.setText("");
        updateTaskUi();
    }

    private void startSpeechInput() {
        if (ArcTaskService.isActive()) return;
        if (!SpeechRecognizer.isRecognitionAvailable(this)) {
            setStatus("Speech recognition is unavailable on this phone.");
            resumeWakeWordIfEnabled();
            return;
        }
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
                @Override public void onError(int error) {
                    releaseSpeechAudioRoute();
                    setStatus("Speech recognition stopped (" + error + "). Try again.");
                    resumeWakeWordIfEnabled();
                }
                @Override public void onResults(Bundle results) {
                    releaseSpeechAudioRoute();
                    List<String> values = results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
                    if (values != null && !values.isEmpty()) {
                        questionField.setText(values.get(0));
                        submitQuestion();
                    } else {
                        setStatus("I didn't catch that. Try again.");
                        resumeWakeWordIfEnabled();
                    }
                }
                @Override public void onPartialResults(Bundle partialResults) { }
                @Override public void onEvent(int eventType, Bundle params) { }
            });
            Intent intent = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault());
            intent.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, false);
            speech.startListening(intent);
        } catch (Exception error) {
            releaseSpeechAudioRoute();
            setStatus("Could not start speech input: " + error.getMessage());
            resumeWakeWordIfEnabled();
        }
    }

    private void routeToBluetoothIfAvailable() {
        if (android.os.Build.VERSION.SDK_INT < 31 || checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) return;
        if (speechAudio != null) return;
        AudioManager audio = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
        if (audio == null) return;
        for (AudioDeviceInfo device : audio.getAvailableCommunicationDevices()) {
            int type = device.getType();
            if (type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || type == AudioDeviceInfo.TYPE_BLE_HEADSET) {
                previousAudioMode = audio.getMode();
                speechAudio = audio;
                audio.setMode(AudioManager.MODE_IN_COMMUNICATION);
                if (!audio.setCommunicationDevice(device)) releaseSpeechAudioRoute();
                return;
            }
        }
    }

    private void releaseSpeechAudioRoute() {
        AudioManager audio = speechAudio;
        speechAudio = null;
        if (Build.VERSION.SDK_INT >= 31 && audio != null) {
            try { audio.clearCommunicationDevice(); }
            finally { audio.setMode(previousAudioMode); }
        }
    }

    @Override public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQUEST_TASK_NOTIFICATIONS) {
            submitQuestion();
            return;
        }
        if (requestCode == REQUEST_WAKE_PERMISSIONS) {
            boolean granted = checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
                    && (Build.VERSION.SDK_INT < 33 || checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                    == PackageManager.PERMISSION_GRANTED);
            if (granted) startWakeWordService();
            else setStatus("Microphone and notification permissions are needed for wake-word listening.");
            return;
        }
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

    private void setStatus(String value) {
        if (status == null) return;
        status.setText(value);
        String normalized = value == null ? "" : value.toLowerCase(Locale.ROOT);
        status.setTextColor(normalized.contains("failed") || normalized.contains("could not")
                || normalized.contains("error") ? ui.error
                : normalized.contains("listening") || normalized.contains("thinking")
                || normalized.contains("asking") || normalized.contains("sending")
                ? ui.primary : ui.onSurfaceVariant);
    }

    private static final class UiPalette {
        final boolean dark;
        final int primary;
        final int onPrimary;
        final int primaryContainer;
        final int onPrimaryContainer;
        final int secondaryContainer;
        final int onSecondaryContainer;
        final int surface;
        final int surfaceContainer;
        final int onSurface;
        final int onSurfaceVariant;
        final int ripple;
        final int error;

        UiPalette(Context context) {
            dark = (context.getResources().getConfiguration().uiMode
                    & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
            if (dark) {
                primary = systemColor(context, "system_accent1_200", 0xffb0c8f9);
                onPrimary = 0xff1f3555;
                primaryContainer = systemColor(context, "system_accent1_800", 0xff354a6b);
                onPrimaryContainer = systemColor(context, "system_accent1_100", 0xffd9e2ff);
                secondaryContainer = systemColor(context, "system_accent2_800", 0xff3d4355);
                onSecondaryContainer = systemColor(context, "system_accent2_100", 0xffe1e2f2);
                surface = systemColor(context, "system_neutral1_900", 0xff111318);
                surfaceContainer = systemColor(context, "system_neutral1_800", 0xff1e222a);
                onSurface = systemColor(context, "system_neutral1_100", 0xffe2e2e9);
                onSurfaceVariant = systemColor(context, "system_neutral2_200", 0xffc4c6d0);
                ripple = 0x33ffffff;
                error = 0xffffb4ab;
            } else {
                primary = systemColor(context, "system_accent1_600", 0xff3f5f90);
                onPrimary = Color.WHITE;
                primaryContainer = systemColor(context, "system_accent1_100", 0xffd9e2ff);
                onPrimaryContainer = systemColor(context, "system_accent1_900", 0xff1b3a66);
                secondaryContainer = systemColor(context, "system_accent2_100", 0xffdce2f4);
                onSecondaryContainer = systemColor(context, "system_accent2_900", 0xff252b3a);
                surface = systemColor(context, "system_neutral1_10", 0xfff9f9ff);
                surfaceContainer = systemColor(context, "system_neutral1_100", 0xffeff0f7);
                onSurface = systemColor(context, "system_neutral1_900", 0xff191c22);
                onSurfaceVariant = systemColor(context, "system_neutral2_700", 0xff44474f);
                ripple = 0x1f000000;
                error = 0xffb3261e;
            }
        }

        private static int systemColor(Context context, String name, int fallback) {
            if (Build.VERSION.SDK_INT < 31) return fallback;
            int id = context.getResources().getIdentifier(name, "color", "android");
            return id == 0 ? fallback : context.getResources().getColor(id, context.getTheme());
        }
    }

    @Override public void onInit(int result) {
        if (result == TextToSpeech.SUCCESS && tts != null) {
            ttsReady = true;
            tts.setLanguage(Locale.getDefault());
            tts.setOnUtteranceProgressListener(new UtteranceProgressListener() {
                @Override public void onStart(String utteranceId) { }
                @Override public void onDone(String utteranceId) {
                    mainHandler.post(() -> {
                        if ("horizon-wake-greeting".equals(utteranceId)) startSpeechInput();
                    });
                }
                @Override public void onError(String utteranceId) {
                    mainHandler.post(() -> {
                        if ("horizon-wake-greeting".equals(utteranceId)) startSpeechInput();
                    });
                }
            });
            speakWakeGreetingWhenReady();
        } else if (wakeGreetingPending) {
            wakeGreetingPending = false;
            startSpeechInput();
        }
    }

    @Override protected void onDestroy() {
        if (wakeReceiverRegistered) {
            unregisterReceiver(wakeWordReceiver);
            unregisterReceiver(taskReceiver);
            wakeReceiverRegistered = false;
        }
        if (speech != null) speech.destroy();
        releaseSpeechAudioRoute();
        if (tts != null) { tts.stop(); tts.shutdown(); }
        worker.shutdownNow();
        if (memory != null) memory.close();
        super.onDestroy();
    }
}
