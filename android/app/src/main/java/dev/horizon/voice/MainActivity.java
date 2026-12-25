package dev.horizon.voice;

import android.annotation.SuppressLint;
import android.annotation.TargetApi;
import android.Manifest;
import android.app.Activity;
import android.app.NotificationManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Insets;
import android.graphics.Typeface;
import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.os.Bundle;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;

import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.text.Editable;
import android.text.InputType;
import android.text.Spannable;
import android.text.SpannableString;
import android.text.TextWatcher;
import android.text.style.StyleSpan;
import android.text.style.TypefaceSpan;
import android.text.style.URLSpan;
import android.text.util.Linkify;
import android.view.Gravity;
import android.view.WindowInsets;
import android.view.WindowInsetsAnimation;
import android.view.Window;
import android.view.View;
import android.view.ViewGroup;
import android.view.ViewTreeObserver;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import android.text.method.LinkMovementMethod;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public final class MainActivity extends Activity {
    private static final int REQUEST_AUDIO = 41;
    private static final int REQUEST_BLUETOOTH = 42;
    private static final int REQUEST_WAKE_PERMISSIONS = 43;
    private static final int REQUEST_TASK_NOTIFICATIONS = 44;
    private static final android.util.LruCache<String, CharSequence> BUBBLES = new android.util.LruCache<>(100);
    public static final String EXTRA_WAKE_WORD_TRIGGERED = "wake_word_triggered";
    static final String EXTRA_CHANNEL = "channel";
    public static final String EXTRA_WAKE_GREETING_SPOKEN = "wake_greeting_spoken";
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private SharedPreferences prefs;
    private SecretStore secrets;  // Set once the first frame is up, or when settings are saved.
    private ChatMemoryStore memory;
    private SpeechRecognizer speech;
    private ArcVoice.Speech greeting;
    private TextView status;
    private TextView titleView;
    private ArcAvatarView avatar;
    private FrameLayout conversationArea;
    private Button jumpToLatest;
    private ArcWidgets.ThinkingDots thinkingDots;
    private boolean listening;
    private Object settingsBackCallback;
    private Object voiceBackCallback;
    private Button menuButton;
    private View menuDot;
    private LinearLayout titlePill;
    private ImageView titleIcon;
    private ArcDrawer drawer;
    private Button voiceChatButton;
    private LinearLayout transcript;
    private LinearLayout page;
    private LinearLayout composer;
    private LinearLayout chatFooter;
    private View emptyState;
    private EditText apiKeyField;
    private EditText modelField;
    private EditText slackChannelField;
    private EditText slackHermesField;
    private EditText slackBorisField;
    private EditText slackTokenField;
    private android.widget.CheckBox slackOptIn;
    private android.widget.CheckBox slackPublicOptIn;
    private android.widget.CheckBox slackExpandedOptIn;
    private EditText questionField;
    private ScrollView setupPanel;
    private ScrollView conversationScroll;
    // Always the transcript's last child; every child before it is one rendered message.
    private LinearLayout tail;
    private TextView seenLabel;
    private ArcWidgets.StepPill stepPill;
    private Button nextStep;
    private Button stopButton;
    private List<ChatMemoryStore.Message> rendered = new ArrayList<>();
    private boolean historyShown;
    // The channel whose messages are on screen, and unsent text left behind in the others.
    private long channel;
    private List<ArcChannels.Channel> channels = new ArrayList<>();
    private final java.util.Map<Long, String> drafts = new java.util.HashMap<>();
    // Counts sent messages, so a transcript read before one was sent can't take it off the screen again.
    private volatile int sends;
    private boolean pillLeaving;
    private final Runnable stepNoticeOver = this::updateTaskUi;
    UiPalette ui;
    private boolean settingsOpen;
    private boolean tabletLayout;
    private boolean scrollQueued;
    private boolean smoothScrollQueued;

    private Button sendButton;
    private Button micButton;
    private Button wakeWordButton;

    // Voice chat: Arc listens, answers aloud and listens again until the user ends it.
    private LinearLayout voicePanel;
    private ArcAvatarView voiceOrb;
    private TextView voiceState;
    private TextView voiceCaption;
    private boolean voiceChat;
    private boolean voiceAwaitingReply;
    private int voiceSilences;
    private final Runnable voiceListen = this::listenInVoiceChat;

    private boolean speechPermissionPending;

    private boolean wakeGreetingPending;
    private boolean wakeReceiverRegistered;
    private boolean wakeSpeechPending;
    private volatile boolean activityResumed;
    private final java.util.concurrent.atomic.AtomicBoolean refreshQueued = new java.util.concurrent.atomic.AtomicBoolean();
    private boolean bluetoothPermissionDenied;
    private AudioManager speechAudio;
    private int previousAudioMode;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final Runnable taskChanged = () -> {
        updateTaskUi();
        restoreLatestConversation();
        showWhatArcOpened();
        continueVoiceChat();
        if (!ArcTaskService.isActive()) resumeWakeWordIfEnabled();
    };
    private final BroadcastReceiver wakeWordReceiver = new BroadcastReceiver() {
        @Override public void onReceive(Context context, Intent intent) {
            String action = intent == null ? null : intent.getAction();
            if (WakeWordService.ACTION_WAKE_DETECTED.equals(action)) {
                // Sent just before the user turned listening off: do not open the microphone.
                if (!prefs.getBoolean("wake_enabled", false)) return;
                NotificationManager notifications = getSystemService(NotificationManager.class);
                if (notifications != null) notifications.cancel(411);
                prefs.edit().remove("wake_token").apply();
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
        ui = new UiPalette();
        styleSystemBars();
        prefs = getSharedPreferences("settings", MODE_PRIVATE);
        memory = new ChatMemoryStore(this);
        channel = ArcChannels.currentId(this);
        buildUi();
        afterFirstFrame(this::finishStarting);
        // A restored or relaunched-from-Recents screen carries the old wake intent; nobody just said "Arc".
        if (saved == null && (getIntent().getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) == 0) {
            handleWakeIntent(getIntent());
            openChannelFrom(getIntent());
        }
    }

    /** Runs {@code work} once the chat is on screen. */
    private void afterFirstFrame(Runnable work) {
        View decor = getWindow().getDecorView();
        decor.getViewTreeObserver().addOnPreDrawListener(new ViewTreeObserver.OnPreDrawListener() {
            @Override public boolean onPreDraw() {
                decor.getViewTreeObserver().removeOnPreDrawListener(this);
                mainHandler.post(work);
                return true;
            }
        });
    }

    /** What the first frame doesn't show. */
    private void finishStarting() {
        buildSettings();
        buildVoicePanel();
        worker.execute(() -> {
            try {
                SecretStore ready = new SecretStore(this);
                runOnUiThread(() -> { if (secrets == null) secrets = ready; });
            } catch (Exception error) {
                runOnUiThread(() -> {
                    if (!isDestroyed()) Toast.makeText(this, "Secure storage could not start.", Toast.LENGTH_LONG).show();
                });
            }
        });
    }

    private void buildUi() {
        tabletLayout = getResources().getConfiguration().screenWidthDp >= 600;
        FrameLayout root = new FrameLayout(this);  // The window behind it is already the surface color.
        page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(dp(16), dp(8), dp(16), dp(8));
        int contentWidth = tabletLayout
                ? dp(Math.min(getResources().getConfiguration().screenWidthDp, 840)) : -1;
        FrameLayout.LayoutParams pageParams = new FrameLayout.LayoutParams(
                contentWidth, -1, Gravity.CENTER);
        FrameLayout chat = new FrameLayout(this);
        chat.setBackgroundColor(ui.surface);
        chat.addView(page, pageParams);
        drawer = new ArcDrawer(this, chat);
        root.addView(drawer, new FrameLayout.LayoutParams(drawer.width(), -1));
        root.addView(chat, new FrameLayout.LayoutParams(-1, -1));

        FrameLayout header = new FrameLayout(this);
        titlePill = new LinearLayout(this);
        titlePill.setId(R.id.channel_title);
        titlePill.setGravity(Gravity.CENTER_VERTICAL);
        titlePill.setPadding(dp(6), 0, dp(18), 0);
        titlePill.setBackground(outlined(ui.secondaryContainer, 26, ui.outline));
        titlePill.setOnClickListener(v -> {
            ArcChannels.Channel open = ArcChannels.byId(channels, channel);
            if (settingsOpen || open == null) return;
            if (open.id == ArcChannels.MAIN) drawer.setOpen(true);
            else new ArcChannelEditor(this, open).show();
        });
        ArcMotion.press(titlePill);
        avatar = new ArcAvatarView(this);
        avatar.setId(R.id.arc_avatar);
        titlePill.addView(avatar, new LinearLayout.LayoutParams(dp(44), dp(44)));
        titleIcon = new ImageView(this);
        LinearLayout.LayoutParams iconSize = new LinearLayout.LayoutParams(dp(20), dp(20));
        iconSize.setMarginStart(dp(4));
        titlePill.addView(titleIcon, iconSize);
        titleView = new TextView(this);
        titleView.setTextSize(17);
        titleView.setTextColor(ui.onSurface);
        titleView.setTypeface(null, android.graphics.Typeface.BOLD);
        titleView.setSingleLine(true);
        titleView.setEllipsize(android.text.TextUtils.TruncateAt.END);
        if (Build.VERSION.SDK_INT >= 28) titleView.setAccessibilityHeading(true);
        titleView.setPadding(dp(6), 0, 0, 0);
        titlePill.addView(titleView, new LinearLayout.LayoutParams(-2, -2));
        FrameLayout.LayoutParams pillSize = new FrameLayout.LayoutParams(-2, dp(52), Gravity.CENTER);
        pillSize.setMarginStart(dp(60));
        pillSize.setMarginEnd(dp(60));
        header.addView(titlePill, pillSize);
        menuButton = iconButton("Channels", R.drawable.ic_arc_menu, ui.onSurface);
        menuButton.setId(R.id.menu_button);
        menuButton.setBackground(outlined(ui.secondaryContainer, 26, ui.outline));
        menuButton.setPadding(dp(14), dp(14), dp(14), dp(14));
        header.addView(menuButton, new FrameLayout.LayoutParams(dp(52), dp(52), Gravity.CENTER_VERTICAL | Gravity.START));
        menuDot = dot();
        FrameLayout.LayoutParams dotSize = new FrameLayout.LayoutParams(dp(10), dp(10), Gravity.TOP | Gravity.START);
        dotSize.setMarginStart(dp(40));
        dotSize.topMargin = dp(5);
        menuDot.setVisibility(View.GONE);
        header.addView(menuDot, dotSize);
        voiceChatButton = iconButton("Start voice chat", R.drawable.ic_voice_chat, ui.primary);
        voiceChatButton.setId(R.id.voice_chat_button);
        voiceChatButton.setBackground(outlined(ui.secondaryContainer, 26, ui.outline));
        voiceChatButton.setPadding(dp(14), dp(14), dp(14), dp(14));
        voiceChatButton.setOnClickListener(v -> startVoiceChat());
        header.addView(voiceChatButton, new FrameLayout.LayoutParams(dp(52), dp(52), Gravity.CENTER_VERTICAL | Gravity.END));
        page.addView(header, new LinearLayout.LayoutParams(-1, dp(58)));
        showTitle();

        setupPanel = new ScrollView(this);
        setupPanel.setId(R.id.setup_panel);
        setupPanel.setFillViewport(true);
        setupPanel.setVisibility(View.GONE);
        page.addView(setupPanel, new LinearLayout.LayoutParams(-1, 0, 1f));
        menuButton.setOnClickListener(v -> {
            if (settingsOpen) setSettingsOpen(false);
            else drawer.setOpen(true);
        });

        conversationScroll = new ScrollView(this);
        conversationScroll.setFillViewport(true);
        conversationScroll.setClipToPadding(false);
        conversationScroll.setVerticalScrollBarEnabled(false);
        // Older messages fade out under the header.
        conversationScroll.setVerticalFadingEdgeEnabled(true);
        conversationScroll.setFadingEdgeLength(dp(28));
        conversationScroll.setOverScrollMode(View.OVER_SCROLL_IF_CONTENT_SCROLLS);
        transcript = new LinearLayout(this);
        transcript.setOrientation(LinearLayout.VERTICAL);
        transcript.setGravity(Gravity.BOTTOM);
        transcript.setPadding(dp(2), dp(12), dp(2), dp(16));
        transcript.setClipToPadding(false);
        conversationScroll.addView(transcript);
        conversationArea = new FrameLayout(this);
        conversationArea.addView(conversationScroll, new FrameLayout.LayoutParams(-1, -1));
        jumpToLatest = iconButton("Jump to latest message", R.drawable.ic_arrow_down, ui.onSurface);
        jumpToLatest.setId(R.id.jump_to_latest);
        jumpToLatest.setBackground(outlined(ui.surfaceContainer, 24, ui.outline));
        jumpToLatest.setElevation(dp(6));
        jumpToLatest.setVisibility(View.GONE);
        jumpToLatest.setOnClickListener(v -> scrollToLatest(true));
        FrameLayout.LayoutParams jumpSize = new FrameLayout.LayoutParams(dp(48), dp(48),
                Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL);
        jumpSize.bottomMargin = dp(10);
        conversationArea.addView(jumpToLatest, jumpSize);
        conversationScroll.setOnScrollChangeListener((v, x, y, oldX, oldY) -> updateJumpToLatest());
        page.addView(conversationArea, new LinearLayout.LayoutParams(-1, 0, 1));
        buildTail();

        chatFooter = new LinearLayout(this);
        chatFooter.setOrientation(LinearLayout.VERTICAL);
        chatFooter.setPadding(0, dp(4), 0, 0);
        page.addView(chatFooter, new LinearLayout.LayoutParams(-1, -2));
        status = new TextView(this);
        status.setTextColor(ui.onSurfaceVariant);
        status.setTextSize(12);
        status.setMaxLines(2);
        status.setEllipsize(android.text.TextUtils.TruncateAt.END);
        status.setPadding(dp(12), dp(7), dp(12), dp(7));
        status.setBackground(roundedBackground(ui.secondaryContainer, 18));
        status.setVisibility(View.GONE);
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        LinearLayout.LayoutParams statusSize = new LinearLayout.LayoutParams(-2, -2);
        statusSize.bottomMargin = dp(8);
        chatFooter.addView(status, statusSize);

        composer = new LinearLayout(this);
        composer.setId(R.id.composer);
        composer.setOrientation(LinearLayout.HORIZONTAL);
        composer.setGravity(Gravity.CENTER_VERTICAL);
        composer.setPadding(dp(6), dp(3), dp(4), dp(3));
        composer.setBackground(outlined(ui.surfaceContainer, 30, ui.outline));
        questionField = field("Message Arc", false);
        questionField.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE | InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        questionField.setMinLines(1);
        questionField.setMaxLines(4);
        questionField.setImeOptions(EditorInfo.IME_ACTION_SEND | EditorInfo.IME_FLAG_NO_EXTRACT_UI);
        questionField.setGravity(Gravity.START | Gravity.CENTER_VERTICAL);
        questionField.setBackground(null);
        questionField.setPadding(dp(14), dp(11), dp(6), dp(11));
        questionField.setMinHeight(dp(52));
        questionField.setId(R.id.message_input);
        composer.addView(questionField, new LinearLayout.LayoutParams(0, -2, 1));
        FrameLayout composerAction = new FrameLayout(this);
        micButton = iconButton("Speak", R.drawable.ic_mic, ui.onSurface);
        micButton.setId(R.id.mic_button);
        micButton.setBackground(rippleBackground(Color.TRANSPARENT, 24));
        sendButton = iconButton("Send message", R.drawable.ic_send, ui.onPrimary);
        sendButton.setId(R.id.send_button);
        stylePrimaryButton(sendButton);
        stopButton = iconButton("Stop", R.drawable.ic_stop, ui.onSurface);
        stopButton.setId(R.id.stop_button);
        stopButton.setVisibility(View.GONE);
        stopButton.setOnClickListener(v -> {
            if (ArcTaskService.speaking() != null) ArcTaskService.hush(this);
            else ArcTaskService.cancel(this);
        });
        composerAction.addView(micButton, new FrameLayout.LayoutParams(-1, -1));
        composerAction.addView(sendButton, new FrameLayout.LayoutParams(-1, -1));
        // Beside Send, so a half-written message never hides it.
        composer.addView(stopButton, new LinearLayout.LayoutParams(dp(48), dp(48)));
        composer.addView(composerAction, new LinearLayout.LayoutParams(dp(48), dp(48)));
        chatFooter.addView(composer, new LinearLayout.LayoutParams(-1, -2));
        updateComposerAction(false);
        micButton.setOnClickListener(v -> startSpeechInput());
        sendButton.setOnClickListener(v -> submitQuestion());
        questionField.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) { }
            @Override public void onTextChanged(CharSequence s, int start, int before, int count) {
                if (s.length() > 0) ArcTaskService.typing();
                updateComposerAction(true);
            }
            @Override public void afterTextChanged(Editable s) { }
        });
        questionField.setOnFocusChangeListener((view, focused) ->
                composer.setBackground(outlined(ui.surfaceContainer, 30, focused ? ui.focusOutline : ui.outline)));
        questionField.setOnEditorActionListener((view, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_SEND) { submitQuestion(); return true; }
            return false;
        });
        voicePanel = new LinearLayout(this);
        voicePanel.setId(R.id.voice_chat_panel);
        voicePanel.setOrientation(LinearLayout.VERTICAL);
        voicePanel.setGravity(Gravity.CENTER_HORIZONTAL);
        voicePanel.setPadding(dp(24), dp(16), dp(24), dp(24));
        voicePanel.setBackgroundColor(ui.surface);
        voicePanel.setClickable(true);  // Touches must not reach the chat underneath.
        voicePanel.setVisibility(View.GONE);
        root.addView(voicePanel, new FrameLayout.LayoutParams(-1, -1));
        if (Build.VERSION.SDK_INT >= 30) {
            Window window = getWindow();
            window.setDecorFitsSystemWindows(false);
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                boolean atBottom = !conversationScroll.canScrollVertically(1);
                Insets bars = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout());
                Insets ime = insets.getInsets(WindowInsets.Type.ime());
                page.setPadding(dp(16) + bars.left, dp(8) + bars.top, dp(16) + bars.right,
                        dp(8) + Math.max(bars.bottom, ime.bottom));
                drawer.setPadding(dp(12) + bars.left, dp(8) + bars.top, 0, dp(8) + bars.bottom);
                voicePanel.setPadding(dp(24) + bars.left, dp(16) + bars.top, dp(24) + bars.right, dp(24) + bars.bottom);
                if (atBottom) scrollToLatest(false);
                return insets;
            });
            animateKeyboard(root);
        } else {
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                page.setPadding(dp(16) + insets.getSystemWindowInsetLeft(),
                        dp(8) + insets.getSystemWindowInsetTop(),
                        dp(16) + insets.getSystemWindowInsetRight(),
                        dp(8) + insets.getSystemWindowInsetBottom());
                drawer.setPadding(dp(12) + insets.getSystemWindowInsetLeft(), dp(8) + insets.getSystemWindowInsetTop(),
                        0, dp(8) + insets.getSystemWindowInsetBottom());
                voicePanel.setPadding(dp(24) + insets.getSystemWindowInsetLeft(), dp(16) + insets.getSystemWindowInsetTop(),
                        dp(24) + insets.getSystemWindowInsetRight(), dp(24) + insets.getSystemWindowInsetBottom());
                return insets;
            });
        }
        setContentView(root);
        page.setFocusableInTouchMode(true);
        page.requestFocus();
        root.requestApplyInsets();
    }

    /** The settings page is filled in once the chat is up, or when it's opened, if that comes first. */
    private void buildSettings() {
        if (wakeWordButton != null) return;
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
        setupContent.addView(section("Slack handoffs"));
        TextView connectionsHint = new TextView(this);
        connectionsHint.setTextColor(ui.onSurfaceVariant);
        connectionsHint.setText("Arc uses Slack for Hermes and Boris. Personal inbox and calendar requests never go to Slack.");
        connectionsHint.setPadding(dp(4), dp(4), dp(4), dp(12));
        setupContent.addView(connectionsHint);

        slackOptIn = new android.widget.CheckBox(this);
        slackOptIn.setText("Send allowed tasks to this Slack channel");
        slackOptIn.setMinHeight(dp(48));
        slackOptIn.setChecked(prefs.getBoolean("slack_delegation_enabled", false));
        slackOptIn.setButtonTintList(new ColorStateList(
                new int[][]{new int[]{android.R.attr.state_checked}, new int[]{}},
                new int[]{ui.primary, ui.onSurfaceVariant}));
        ArcMotion.press(slackOptIn);
        setupContent.addView(slackOptIn);
        slackChannelField = field("Slack channel ID", false);
        slackChannelField.setText(prefs.getString("slack_channel", ""));
        setupContent.addView(slackChannelField);
        slackPublicOptIn = new android.widget.CheckBox(this);
        slackPublicOptIn.setText("Allow limited, non-sensitive tasks in this workspace-wide channel");
        slackPublicOptIn.setMinHeight(dp(48));
        slackPublicOptIn.setChecked(!slackChannelField.getText().toString().isEmpty()
                && slackChannelField.getText().toString().equals(prefs.getString("slack_public_channel", "")));
        slackPublicOptIn.setButtonTintList(slackOptIn.getButtonTintList());
        ArcMotion.press(slackPublicOptIn);
        setupContent.addView(slackPublicOptIn);
        slackExpandedOptIn = new android.widget.CheckBox(this);
        slackExpandedOptIn.setText("Allow all supported agent tasks here, including read-only email and calendar questions. Channel members can see requests and replies.");
        slackExpandedOptIn.setId(R.id.slack_expanded_handoffs);
        slackExpandedOptIn.setMinHeight(dp(48));
        slackExpandedOptIn.setButtonTintList(slackOptIn.getButtonTintList());
        slackExpandedOptIn.setChecked(!slackChannelField.getText().toString().isEmpty()
                && slackChannelField.getText().toString().equals(prefs.getString("slack_expanded_channel", "")));
        setupContent.addView(slackExpandedOptIn);
        slackChannelField.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) { }
            @Override public void onTextChanged(CharSequence s, int start, int before, int count) {
                slackPublicOptIn.setChecked(false);
                slackExpandedOptIn.setChecked(false);
            }
            @Override public void afterTextChanged(Editable s) { }
        });
        slackHermesField = field("Hermes Slack member ID", false);
        slackHermesField.setText(prefs.getString("slack_hermes_member", ""));
        setupContent.addView(slackHermesField);
        slackBorisField = field("Boris Slack member ID", false);
        slackBorisField.setText(prefs.getString("slack_boris_member", ""));
        setupContent.addView(slackBorisField);
        slackTokenField = field("Arc Slack bot token (leave blank to keep saved)", true);
        slackTokenField.setId(R.id.slack_bot_token);
        setupContent.addView(slackTokenField);

        Button save = button("Save settings");
        save.setId(R.id.save_arc_settings);
        stylePrimaryButton(save);
        save.setOnClickListener(v -> saveSettings(slackExpandedOptIn.isChecked()));
        setupContent.addView(save);

        setupContent.addView(section("Voice"));
        wakeWordButton = button("Wake word");
        wakeWordButton.setId(R.id.wake_word_toggle);
        wakeWordButton.setOnClickListener(v -> toggleWakeWord());
        setupContent.addView(wakeWordButton);
        wakeWordButton.setEnabled(!ArcTaskService.isActive());
        updateWakeWordButton();

        setupPanel.addView(setupContent);
        refreshSettingsFields();
    }

    private void updateComposerAction(boolean animate) {
        boolean hasDraft = !questionField.getText().toString().trim().isEmpty();
        // Work in another channel doesn't take over this one's buttons.
        boolean busy = ArcTaskService.channel() == channel;
        show(stopButton, busy, animate);
        show(sendButton, hasDraft, animate);
        show(micButton, !busy && !hasDraft, animate);
        ((View) sendButton.getParent()).setVisibility(busy && !hasDraft ? View.GONE : View.VISIBLE);
    }

    private static void show(Button button, boolean visible, boolean animate) {
        if (visible == (button.getVisibility() == View.VISIBLE)) return;
        button.setVisibility(visible ? View.VISIBLE : View.GONE);
        if (visible && animate) ArcMotion.popIn(button, true);
    }

    @TargetApi(30)
    private void animateKeyboard(View root) {
        root.setWindowInsetsAnimationCallback(new WindowInsetsAnimation.Callback(
                WindowInsetsAnimation.Callback.DISPATCH_MODE_CONTINUE_ON_SUBTREE) {
            private int finalBottom;

            @Override public WindowInsetsAnimation.Bounds onStart(WindowInsetsAnimation animation,
                    WindowInsetsAnimation.Bounds bounds) {
                if ((animation.getTypeMask() & WindowInsets.Type.ime()) != 0) {
                    finalBottom = page.getPaddingBottom() - dp(8);
                }
                return bounds;
            }

            @Override public WindowInsets onProgress(WindowInsets insets, List<WindowInsetsAnimation> running) {
                for (WindowInsetsAnimation animation : running) {
                    if ((animation.getTypeMask() & WindowInsets.Type.ime()) == 0) continue;
                    int bottom = insets.getInsets(WindowInsets.Type.ime() | WindowInsets.Type.systemBars()
                            | WindowInsets.Type.displayCutout()).bottom;
                    if (!settingsOpen && android.animation.ValueAnimator.areAnimatorsEnabled()) {
                        chatFooter.setTranslationY(finalBottom - bottom);
                    }
                    break;
                }
                return insets;
            }

            @Override public void onEnd(WindowInsetsAnimation animation) {
                if ((animation.getTypeMask() & WindowInsets.Type.ime()) != 0) chatFooter.setTranslationY(0);
            }
        });
    }

    private void scrollToLatest(boolean animate) {
        smoothScrollQueued |= animate;
        if (scrollQueued) return;
        scrollQueued = true;
        ViewTreeObserver observer = conversationScroll.getViewTreeObserver();
        observer.addOnPreDrawListener(new ViewTreeObserver.OnPreDrawListener() {
            @Override public boolean onPreDraw() {
                conversationScroll.getViewTreeObserver().removeOnPreDrawListener(this);
                scrollQueued = false;
                boolean smooth = smoothScrollQueued;
                smoothScrollQueued = false;
                finishScrollToLatest(smooth);
                return true;
            }
        });
        conversationScroll.invalidate();
    }

    private void finishScrollToLatest(boolean animate) {
        if (settingsOpen || isDestroyed()) return;
        int bottom = Math.max(0, transcript.getHeight() - conversationScroll.getHeight());
        if (animate && android.animation.ValueAnimator.areAnimatorsEnabled()) {
            conversationScroll.smoothScrollTo(0, bottom);
        } else conversationScroll.scrollTo(0, bottom);
    }

    /** Brings the conversation and the channel list up to date, and shows another channel if one was opened. */
    private void restoreLatestConversation() {
        // One that hasn't started yet will read everything there is to show.
        if (refreshQueued.getAndSet(true)) return;
        worker.execute(() -> {
            refreshQueued.set(false);
            try {
                int asOf = sends;
                long open = ArcChannels.currentId(this);
                if (activityResumed) memory.markRead(open);
                List<ArcChannels.Channel> all = memory.channels();
                // Read before the database: a message that starts its turn in between is then in both, not in neither.
                List<ChatMemoryStore.Message> waiting, saved;
                synchronized (ArcTaskService.TRANSCRIPT) {
                    waiting = ArcTaskService.pending(open);
                    saved = new ArrayList<>(memory.getArcMessages(open));
                }
                java.util.Set<String> started = new java.util.HashSet<>();
                for (ChatMemoryStore.Message message : saved) started.add(message.getTurnId());
                for (ChatMemoryStore.Message message : waiting) if (!started.contains(message.getTurnId())) saved.add(message);
                // Formatted here, so the screen only has to lay it out.
                for (ChatMemoryStore.Message message : saved) bubbleText(message);
                runOnUiThread(() -> {
                    // If the channel changed meanwhile, another update is on its way.
                    if (isDestroyed() || asOf != sends || open != ArcChannels.currentId(this)) return;
                    channels = all;
                    if (open != channel) leaveChannelFor(open);
                    boolean initial = !historyShown;
                    historyShown = true;
                    boolean follow = initial || !conversationScroll.canScrollVertically(1);
                    int start = 0;
                    while (start < rendered.size() && start < saved.size()) {
                        ChatMemoryStore.Message a = rendered.get(start), b = saved.get(start);
                        // A message gets its turn's ID once Arc takes it, but it's the same bubble, maybe mid-animation.
                        boolean sameTurn = a.getTurnId().equals(b.getTurnId()) || a.getTurnId().startsWith(ArcTaskService.WAITING);
                        if (!sameTurn || !a.getRole().equals(b.getRole()) || !a.getContent().equals(b.getContent())) break;
                        start++;
                    }
                    // A reply lands above messages still waiting, so only what follows it is laid out again, and
                    // only what wasn't on screen yet is animated.
                    List<String> onScreen = new ArrayList<>();
                    for (int i = start; i < rendered.size(); i++) {
                        onScreen.add(rendered.get(i).getRole() + rendered.get(i).getContent());
                    }
                    if (!onScreen.isEmpty()) transcript.removeViews(start, onScreen.size());
                    for (int i = start; i < saved.size(); i++) {
                        ChatMemoryStore.Message message = saved.get(i);
                        boolean known = onScreen.remove(message.getRole() + message.getContent());
                        addMessageBubble(message, i == 0 ? null : saved.get(i - 1), !initial && follow && !known);
                    }
                    if (saved.isEmpty() && emptyState == null) {
                        emptyState = createEmptyState();
                        transcript.addView(emptyState, 0, new LinearLayout.LayoutParams(-1, -1));
                    }
                    rendered = saved;
                    for (int i = Math.max(0, start - 1); i < saved.size(); i++) shapeBubble(saved, i);
                    updateTaskUi();
                    if (follow && start < saved.size()) scrollToLatest(!initial);
                });
            } catch (Exception error) {
                runOnUiThread(() -> setStatus("Local chat memory could not be loaded."));
            }
        });
    }

    private void leaveChannelFor(long next) {
        String draft = questionField.getText().toString();
        if (draft.trim().isEmpty()) drafts.remove(channel);
        else drafts.put(channel, draft);
        channel = next;
        String kept = drafts.remove(next);
        questionField.setText(kept == null ? "" : kept);
        questionField.setSelection(questionField.length());
        ArcMotion.y(transcript).snap(0f);
        transcript.removeViews(0, transcript.indexOfChild(tail));
        emptyState = null;
        rendered = new ArrayList<>();
        historyShown = false;
        ArcMotion.enterFrom(conversationArea, 0f, dp(10), 1f, ArcMotion.GENTLE, 0);
    }

    /** Opens a channel. The screen follows once it is saved as the open one. */
    void openChannel(long id) { background(() -> ArcChannels.open(this, id), failure -> { if (failure != null) setStatus(failure); }); }

    private void openChannelFrom(Intent intent) {
        long id = intent == null ? 0 : intent.getLongExtra(EXTRA_CHANNEL, 0);
        if (id == 0) return;
        intent.removeExtra(EXTRA_CHANNEL);
        setSettingsOpen(false);
        closeDrawer();
        openChannel(id);
    }

    void closeDrawer() { drawer.setOpen(false); }

    boolean settingsOpen() { return settingsOpen; }

    /** Does storage work off the main thread, then hands back what went wrong, or null. */
    void background(Runnable work, java.util.function.Consumer<String> done) {
        worker.execute(() -> {
            String failure = null;
            try { work.run(); }
            catch (IllegalArgumentException refused) { failure = refused.getMessage(); }
            catch (RuntimeException broken) { failure = "I couldn't save that. Try again."; }
            String result = failure;
            runOnUiThread(() -> { if (!isDestroyed()) done.accept(result); });
        });
    }

    private void showTitle() {
        ArcChannels.Channel open = ArcChannels.byId(channels, channel);
        titleView.setText(settingsOpen ? "Settings" : open == null ? "Arc" : open.name);
        boolean icon = !settingsOpen && open != null && open.id != ArcChannels.MAIN;
        titleIcon.setVisibility(icon ? View.VISIBLE : View.GONE);
        if (icon) {
            titleIcon.setImageResource(ArcChannels.icon(open));
            titleIcon.setColorFilter(ArcChannels.color(open));
        }
        titlePill.setPadding(dp(settingsOpen ? 10 : 6), 0, dp(18), 0);
        boolean unread = false;
        for (ArcChannels.Channel other : channels) unread |= other.unread && other.id != channel;
        menuDot.setVisibility(unread && !settingsOpen ? View.VISIBLE : View.GONE);
        menuButton.setContentDescription(settingsOpen ? "Back to chat" : unread ? "Channels. New reply" : "Channels");
    }

    private String channelName(long id) {
        ArcChannels.Channel found = ArcChannels.byId(channels, id);
        return found == null ? "another channel" : found.name;
    }

    private void updateTaskUi() {
        boolean busy = ArcTaskService.isActive();
        long working = ArcTaskService.channel();
        boolean here = busy && working == channel;
        boolean reading = ArcTaskService.speaking() != null;
        boolean follow = !conversationScroll.canScrollVertically(1);
        if (!busy) {
            String unsent = ArcTaskService.takeUnsent(this);
            if (!unsent.isEmpty()) {
                String draft = questionField.getText().toString();
                questionField.setText(draft.isEmpty() ? unsent : unsent + "\n" + draft);
                questionField.setSelection(questionField.length());
            }
        }
        if (wakeWordButton != null) wakeWordButton.setEnabled(!busy);
        stopButton.setContentDescription(reading ? "Stop reading aloud" : "Stop");
        updateComposerAction(true);
        showProgress(here && !reading && !listening);
        avatar.setState(listening ? ArcAvatarView.LISTENING
                : reading ? ArcAvatarView.SPEAKING
                : here ? ArcAvatarView.THINKING : ArcAvatarView.IDLE);
        SharedPreferences journal = ArcTaskService.journal(this);
        showTitle();
        drawer.show(channels, channel, working, ArcTaskService.step());
        setStatus(busy ? here || ArcTaskService.pending(channel).isEmpty() ? "" : "I'll get to this once I'm done in " + channelName(working) + "." :
                journal.getBoolean("in_flight", false) ? interrupted(journal.getString(ArcTaskService.HANDED_OFF, ""))
                : journal.getBoolean("service_failed", false) ? "Android wouldn't let me start that. Try again?" : "Ready");
        if (follow && !settingsOpen) scrollToLatest(false);
    }

    private static String interrupted(String handedTo) {
        return handedTo.isEmpty() ? "I got interrupted. If that was a laptop request, check there before asking again."
                : "I got interrupted after messaging " + handedTo + ". Check Slack before asking again.";
    }

    /** The end of the chat while Arc works: "Seen", then typing dots, with each new step shown briefly in their place. */
    private void showProgress(boolean show) {
        String step = show ? ArcTaskService.step() : "";
        long left = step.isEmpty() ? 0 : ArcTaskService.stepNoticeLeft();
        boolean pill = left > 0;
        mainHandler.removeCallbacks(stepNoticeOver);
        if (pill) mainHandler.postDelayed(stepNoticeOver, left);
        seenLabel.setVisibility(show && ArcTaskService.seen() ? View.VISIBLE : View.GONE);
        if (step.isEmpty()) avatar.setShape(ArcAvatarView.FREE);
        else {
            int icon = step.startsWith("Messaging") ? R.drawable.ic_step_send
                    : step.startsWith("Boris") ? R.drawable.ic_step_search
                    : step.startsWith("Hermes") ? R.drawable.ic_step_laptop
                    : step.startsWith("Reading") ? R.drawable.ic_step_check : R.drawable.ic_stop;
            // The face keeps the step's shape after its notice has gone.
            avatar.setShape(icon == R.drawable.ic_step_send ? ArcAvatarView.ORBIT
                    : icon == R.drawable.ic_step_search ? ArcAvatarView.RIPPLE
                    : icon == R.drawable.ic_step_laptop ? ArcAvatarView.CLOVER : ArcAvatarView.FREE);
            if (pill) {
                stepPill.show(step, icon);
                if (pillLeaving || stepPill.getVisibility() != View.VISIBLE) appear(stepPill);
                stepPill.setVisibility(View.VISIBLE);
                pillLeaving = false;
            }
        }
        if (!show) {
            pillLeaving = false;
            stepPill.setVisibility(View.GONE);
        } else if (!pill && !pillLeaving && stepPill.getVisibility() == View.VISIBLE) {
            pillLeaving = true;
            ArcMotion.scale(stepPill).spec(ArcMotion.SNAPPY).to(.85f);
            ArcMotion.alpha(stepPill).spec(ArcMotion.SNAPPY).to(0f, () -> {
                if (!pillLeaving) return;
                pillLeaving = false;
                stepPill.setVisibility(View.GONE);
                updateTaskUi();
            });
        }
        // The dots take over once the notice has faded.
        boolean dots = show && stepPill.getVisibility() != View.VISIBLE;
        if (dots && thinkingDots.getVisibility() != View.VISIBLE) appear(thinkingDots);
        thinkingDots.setVisibility(dots ? View.VISIBLE : View.GONE);
        ChatMemoryStore.Message last = rendered.isEmpty() ? null : rendered.get(rendered.size() - 1);
        String next = last == null || !"assistant".equals(last.getRole()) ? ""
                : ArcTaskService.suggestion(this, last.getTurnId());
        if (!next.isEmpty() && nextStep.getVisibility() != View.VISIBLE) appear(nextStep);
        nextStep.setText(next);
        nextStep.setVisibility(next.isEmpty() ? View.GONE : View.VISIBLE);
    }

    private void appear(View view) {
        view.setPivotX(0f);
        view.setPivotY(dp(44));
        ArcMotion.enterFrom(view, 0f, dp(8), .6f, ArcMotion.BOUNCY, 0);
    }

    private LinearLayout.LayoutParams tailSize() {
        LinearLayout.LayoutParams size = new LinearLayout.LayoutParams(-2, -2);
        size.gravity = Gravity.START;
        size.topMargin = dp(14);
        return size;
    }

    private void buildTail() {
        tail = new LinearLayout(this);
        tail.setOrientation(LinearLayout.VERTICAL);
        seenLabel = new TextView(this);
        seenLabel.setId(R.id.seen_label);
        seenLabel.setText("Seen");
        seenLabel.setTextSize(12);
        seenLabel.setTextColor(ui.onSurfaceVariant);
        seenLabel.setVisibility(View.GONE);
        LinearLayout.LayoutParams seenSize = tailSize();
        seenSize.gravity = Gravity.END;
        seenSize.topMargin = dp(6);
        seenSize.setMarginEnd(dp(4));
        tail.addView(seenLabel, seenSize);
        thinkingDots = new ArcWidgets.ThinkingDots(this, ui.onSecondaryContainer);
        thinkingDots.setId(R.id.thinking_indicator);
        thinkingDots.setBackground(drawable(ui.secondaryContainer, 22));
        thinkingDots.setVisibility(View.GONE);
        tail.addView(thinkingDots, tailSize());
        stepPill = new ArcWidgets.StepPill(this, ui.onSurfaceVariant, ui.onSurface);
        stepPill.setId(R.id.arc_task_activity);
        stepPill.setBackground(outlined(ui.surface, 22, ui.outline));
        stepPill.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        stepPill.setVisibility(View.GONE);
        tail.addView(stepPill, tailSize());
        nextStep = button("");
        nextStep.setId(R.id.next_step);
        nextStep.setTextSize(15);
        nextStep.setPadding(dp(16), 0, dp(18), 0);
        nextStep.setCompoundDrawablePadding(dp(8));
        setButtonIcon(nextStep, R.drawable.ic_next, ui.onSurfaceVariant);
        GradientDrawable mask = roundedBackground(Color.WHITE, 24);
        nextStep.setBackground(new RippleDrawable(ColorStateList.valueOf(ui.ripple),
                outlined(ui.surface, 24, ui.outline), mask));
        nextStep.setVisibility(View.GONE);
        nextStep.setOnClickListener(v -> {
            String next = nextStep.getText().toString();
            if (!next.isEmpty()) send(next);
        });
        tail.addView(nextStep, tailSize());
        transcript.addView(tail, new LinearLayout.LayoutParams(-1, -2));
    }

    TextView section(String value) {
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

    GradientDrawable outlined(int color, int radiusDp, int border) {
        GradientDrawable shape = drawable(color, radiusDp);
        shape.setStroke(dp(1), border);
        return shape;
    }

    RippleDrawable rippleBackground(int color, int radiusDp) {
        GradientDrawable shape = roundedBackground(color, radiusDp);
        GradientDrawable mask = roundedBackground(Color.WHITE, radiusDp);
        return new RippleDrawable(ColorStateList.valueOf(ui.ripple), shape, mask);
    }

    android.graphics.drawable.Drawable selectedRow() {
        return new RippleDrawable(ColorStateList.valueOf(ui.ripple), outlined(ui.surfaceContainer, 24, ui.outline), null);
    }

    /** Marks something new. */
    View dot() {
        View dot = new View(this);
        dot.setBackground(drawable(ui.primary, 6));
        dot.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        return dot;
    }

    void stylePrimaryButton(Button target) {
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
            window.getDecorView().setSystemUiVisibility(0);
        } else {
            window.setStatusBarColor(ui.surface);
            window.setNavigationBarColor(ui.surface);
            window.getDecorView().setSystemUiVisibility(0);
        }
    }

    void hideKeyboard() {
        View focus = getCurrentFocus();
        android.view.inputmethod.InputMethodManager keyboard =
                getSystemService(android.view.inputmethod.InputMethodManager.class);
        if (keyboard != null && focus != null) keyboard.hideSoftInputFromWindow(focus.getWindowToken(), 0);
        page.requestFocus();
    }

    void setSettingsOpen(boolean open) {
        if (settingsOpen == open) return;
        boolean follow = !conversationScroll.canScrollVertically(1);
        closeDrawer();
        hideKeyboard();
        settingsOpen = open;
        if (open) {
            buildSettings();
            refreshSettingsFields();
        }
        setupPanel.setVisibility(open ? View.VISIBLE : View.GONE);
        conversationArea.setVisibility(open ? View.GONE : View.VISIBLE);
        chatFooter.setTranslationY(0);
        chatFooter.setVisibility(open ? View.GONE : View.VISIBLE);
        ArcMotion.slideIn(open ? setupPanel : conversationArea, open);
        if (!open) ArcMotion.enterFrom(chatFooter, 0f, dp(18), 1f, ArcMotion.GENTLE, 40);
        avatar.setVisibility(open ? View.GONE : View.VISIBLE);
        voiceChatButton.setVisibility(open ? View.GONE : View.VISIBLE);
        if (!open) ArcMotion.enterFrom(avatar, 0f, -dp(10), .6f, ArcMotion.BOUNCY, 0);
        ArcMotion.enterFrom(titleView, 0f, 0f, .9f, ArcMotion.BOUNCY, 0);
        ArcMotion.spinSwap(menuButton, open, () -> setButtonIcon(menuButton,
                open ? R.drawable.ic_arc_back : R.drawable.ic_arc_menu, ui.onSurface));
        updateSettingsBack(open);
        updateTaskUi();
        if (!open && follow) scrollToLatest(false);
    }

    @Override public void onBackPressed() {
        if (voiceChat) {
            endVoiceChat(true);
            return;
        }
        if (settingsOpen) {
            setSettingsOpen(false);
            return;
        }
        if (drawer.isOpen()) {
            closeDrawer();
            return;
        }
        super.onBackPressed();
    }

    private void setListening(boolean value) {
        listening = value;
        avatar.setState(value ? ArcAvatarView.LISTENING
                : ArcTaskService.isActive() ? ArcAvatarView.THINKING : ArcAvatarView.IDLE);
    }

    private void updateJumpToLatest() {
        int remaining = transcript.getHeight() - conversationScroll.getHeight() - conversationScroll.getScrollY();
        boolean show = !settingsOpen && remaining > dp(240);
        if (show == (jumpToLatest.getVisibility() == View.VISIBLE)) return;
        if (show) {
            jumpToLatest.setVisibility(View.VISIBLE);
            ArcMotion.enterFrom(jumpToLatest, 0f, dp(24), .5f, ArcMotion.BOUNCY, 0);
        } else {
            ArcMotion.scale(jumpToLatest).spec(ArcMotion.SNAPPY).to(.5f, () -> {
                if (jumpToLatest.getScaleX() <= .51f) jumpToLatest.setVisibility(View.GONE);
            });
            ArcMotion.alpha(jumpToLatest).spec(ArcMotion.SNAPPY).to(0f);
        }
    }

    private void copyMessage(String content) {
        android.content.ClipboardManager clipboard = getSystemService(android.content.ClipboardManager.class);
        if (clipboard == null) return;
        clipboard.setPrimaryClip(android.content.ClipData.newPlainText("Arc message",
                ArcReplyFormat.parse(content).text));
        // Android 13+ shows its own clipboard confirmation.
        if (Build.VERSION.SDK_INT < 33) Toast.makeText(this, "Copied", Toast.LENGTH_SHORT).show();
    }

    /** Android 13+ sends back gestures to registered callbacks instead of onBackPressed. */
    private void updateVoiceBack(boolean open) {
        if (Build.VERSION.SDK_INT < 33) return;
        android.window.OnBackInvokedDispatcher dispatcher = getOnBackInvokedDispatcher();
        if (open && voiceBackCallback == null) {
            android.window.OnBackInvokedCallback callback = () -> endVoiceChat(true);
            voiceBackCallback = callback;
            dispatcher.registerOnBackInvokedCallback(
                    android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, callback);
        } else if (!open && voiceBackCallback != null) {
            dispatcher.unregisterOnBackInvokedCallback((android.window.OnBackInvokedCallback) voiceBackCallback);
            voiceBackCallback = null;
        }
    }

    /** Predictive back on Android 14+: the settings page follows the back gesture before closing. */
    private void updateSettingsBack(boolean open) {
        if (Build.VERSION.SDK_INT < 33) return;
        android.window.OnBackInvokedDispatcher dispatcher = getOnBackInvokedDispatcher();
        if (open && settingsBackCallback == null) {
            android.window.OnBackInvokedCallback callback = Build.VERSION.SDK_INT >= 34
                    ? settingsBackAnimation() : () -> setSettingsOpen(false);
            settingsBackCallback = callback;
            dispatcher.registerOnBackInvokedCallback(
                    android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, callback);
        } else if (!open && settingsBackCallback != null) {
            dispatcher.unregisterOnBackInvokedCallback(
                    (android.window.OnBackInvokedCallback) settingsBackCallback);
            settingsBackCallback = null;
        }
    }

    @TargetApi(34)
    private android.window.OnBackInvokedCallback settingsBackAnimation() {
        return new android.window.OnBackAnimationCallback() {
            private float edge = 1f;

            @Override public void onBackStarted(android.window.BackEvent event) {
                edge = event.getSwipeEdge() == android.window.BackEvent.EDGE_RIGHT ? -1f : 1f;
                ArcMotion.x(setupPanel).cancel();
                ArcMotion.scale(setupPanel).cancel();
                ArcMotion.alpha(setupPanel).cancel();
                setupPanel.setPivotX(edge > 0 ? setupPanel.getWidth() : 0f);
                setupPanel.setPivotY(setupPanel.getHeight() / 2f);
            }

            @Override public void onBackProgressed(android.window.BackEvent event) {
                float p = event.getProgress();
                setupPanel.setTranslationX(edge * p * dp(28));
                setupPanel.setScaleX(1f - .08f * p);
                setupPanel.setScaleY(1f - .08f * p);
                setupPanel.setAlpha(1f - .35f * p);
            }

            @Override public void onBackCancelled() {
                ArcMotion.x(setupPanel).spec(ArcMotion.BOUNCY).to(0f);
                ArcMotion.scale(setupPanel).spec(ArcMotion.BOUNCY).to(1f);
                ArcMotion.alpha(setupPanel).spec(ArcMotion.GENTLE).to(1f);
            }

            @Override public void onBackInvoked() {
                setSettingsOpen(false);
                setupPanel.setTranslationX(0f);
                setupPanel.setScaleX(1f);
                setupPanel.setScaleY(1f);
                setupPanel.setAlpha(1f);
            }
        };
    }

    private View createEmptyState() {
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setGravity(Gravity.CENTER);
        content.setPadding(dp(28), dp(16), dp(28), dp(24));

        TextView greeting = new TextView(this);
        ArcChannels.Channel open = ArcChannels.byId(channels, channel);
        boolean focused = open != null && open.id != ArcChannels.MAIN;
        greeting.setText(focused ? open.name : "What’s on your mind?");
        greeting.setTextColor(ui.onSurface);
        greeting.setTextSize(28);
        greeting.setTypeface(null, android.graphics.Typeface.BOLD);
        greeting.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams greetingParams = new LinearLayout.LayoutParams(-2, -2);
        content.addView(greeting, greetingParams);

        TextView hint = new TextView(this);
        hint.setText(!focused ? "Type or speak to Arc." : open.about.isEmpty() ? "Nothing here yet. Type or speak to Arc." : open.about);
        hint.setTextColor(ui.onSurfaceVariant);
        hint.setTextSize(15);
        hint.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams hintParams = new LinearLayout.LayoutParams(-2, -2);
        hintParams.topMargin = dp(10);
        content.addView(hint, hintParams);
        ArcMotion.enterFrom(greeting, 0f, dp(14), .94f, ArcMotion.GENTLE, 120);
        ArcMotion.enterFrom(hint, 0f, dp(10), 1f, ArcMotion.GENTLE, 260);
        return content;
    }

    /** @param previous the message before this one, or null */
    private void addMessageBubble(ChatMemoryStore.Message message, ChatMemoryStore.Message previous, boolean animate) {
        String content = message.getContent();
        if (emptyState != null) {
            transcript.removeView(emptyState);
            emptyState = null;
        }
        boolean fromUser = "user".equals(message.getRole());
        boolean grouped = previous != null && previous.getRole().equals(message.getRole());
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.VERTICAL);
        row.setGravity(fromUser ? Gravity.END : Gravity.START);
        // A quiet hour starts a new stretch of conversation.
        if (message.getCreatedAt() > 0 && (previous == null
                || message.getCreatedAt() - previous.getCreatedAt() >= 60 * 60_000L)) {
            grouped = false;
            TextView time = new TextView(this);
            time.setText(ArcWidgets.when(this, message.getCreatedAt()));
            time.setTextSize(12);
            time.setTextColor(ui.onSurfaceVariant);
            time.setGravity(Gravity.CENTER);
            LinearLayout.LayoutParams timeSize = new LinearLayout.LayoutParams(-1, -2);
            timeSize.topMargin = dp(10);
            timeSize.bottomMargin = dp(18);
            row.addView(time, timeSize);
        }
        ImageView copyIcon = new ImageView(this);
        copyIcon.setImageResource(R.drawable.ic_copy);
        copyIcon.setColorFilter(ui.onSurfaceVariant);
        ArcWidgets.SwipeToCopy swipe = new ArcWidgets.SwipeToCopy(this, row, copyIcon,
                fromUser ? -1 : 1, () -> copyMessage(content));
        FrameLayout.LayoutParams iconSize = new FrameLayout.LayoutParams(dp(24), dp(24),
                Gravity.CENTER_VERTICAL | (fromUser ? Gravity.END : Gravity.START));
        iconSize.setMarginStart(dp(14));
        iconSize.setMarginEnd(dp(14));
        swipe.addView(copyIcon, iconSize);
        swipe.addView(row, new FrameLayout.LayoutParams(-1, -2));
        LinearLayout.LayoutParams rowParams = new LinearLayout.LayoutParams(-1, -2);
        rowParams.topMargin = dp(grouped ? 3 : 14);
        transcript.addView(swipe, transcript.indexOfChild(tail), rowParams);

        ArcWidgets.RevealText bubble = new ArcWidgets.RevealText(this);
        bubble.setAccessibilityDelegate(new View.AccessibilityDelegate() {
            @Override public void onInitializeAccessibilityNodeInfo(View view,
                    android.view.accessibility.AccessibilityNodeInfo info) {
                super.onInitializeAccessibilityNodeInfo(view, info);
                info.setText(new android.text.SpannableStringBuilder(fromUser ? "You: " : "Arc: ")
                        .append(info.getText()));
            }
        });
        bubble.setTextColor(fromUser ? Color.WHITE : ui.onSecondaryContainer);
        bubble.setLinkTextColor(fromUser ? Color.WHITE : ui.primary);
        bubble.setTextSize(16);
        bubble.setLineSpacing(dp(4), 1f);
        bubble.setPadding(dp(16), dp(12), dp(16), dp(12));
        GradientDrawable fill = fromUser
                ? new GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM, new int[]{ui.coralTop, ui.coralBottom})
                : drawable(ui.secondaryContainer, 24);
        fill.setCornerRadius(dp(24));
        bubble.setBackground(fill);
        bubble.setMaxWidth(dp(tabletLayout ? 680 : 360));
        bubble.setTextIsSelectable(true);
        bubble.setMovementMethod(LinkMovementMethod.getInstance());
        // Last, because everything above would otherwise set the text again.
        bubble.setText(bubbleText(message));
        LinearLayout.LayoutParams bubbleParams = new LinearLayout.LayoutParams(-2, -2);
        bubbleParams.setMarginStart(fromUser ? dp(40) : 0);
        bubbleParams.setMarginEnd(fromUser ? 0 : dp(40));
        row.addView(bubble, bubbleParams);
        swipe.setTag(fill);
        if (animate) {
            bubble.addOnLayoutChangeListener(new View.OnLayoutChangeListener() {
                @Override public void onLayoutChange(View v, int l, int t, int r, int b,
                        int ol, int ot, int or, int ob) {
                    v.removeOnLayoutChangeListener(this);
                    v.setPivotX(fromUser ? v.getWidth() : 0f);
                    v.setPivotY(fromUser ? v.getHeight() : 0f);
                }
            });
            if (fromUser) {
                ArcMotion.enterFrom(bubble, 0f, dp(36), .82f, ArcMotion.BOUNCY, 0);
            } else {
                ArcMotion.enterFrom(bubble, -dp(8), dp(6), .88f, ArcMotion.BOUNCY, 0);
                bubble.reveal();
            }
        }
    }

    /** Messages sent in a row lock together: the corners between them, on their sender's side, are tight. */
    private void shapeBubble(List<ChatMemoryStore.Message> messages, int index) {
        boolean fromUser = "user".equals(messages.get(index).getRole());
        float full = dp(22);
        float above = joined(messages, index) ? dp(6) : full;
        float below = joined(messages, index + 1) ? dp(6) : full;
        GradientDrawable fill = (GradientDrawable) transcript.getChildAt(index).getTag();
        // Pairs of radii, clockwise from the top left.
        fill.setCornerRadii(fromUser ? new float[]{full, full, above, above, below, below, full, full}
                : new float[]{above, above, full, full, full, full, below, below});
    }

    private static boolean joined(List<ChatMemoryStore.Message> messages, int index) {
        return index > 0 && index < messages.size()
                && messages.get(index).getRole().equals(messages.get(index - 1).getRole())
                && messages.get(index).getCreatedAt() - messages.get(index - 1).getCreatedAt() < 60 * 60_000L;
    }

    /** A message as its bubble shows it, with its links and styles. Any thread. */
    private static CharSequence bubbleText(ChatMemoryStore.Message message) {
        boolean fromUser = "user".equals(message.getRole());
        String key = (fromUser ? "u" : "a") + message.getContent();
        CharSequence text = BUBBLES.get(key);
        if (text != null) return text;
        if (fromUser) {
            SpannableString linked = new SpannableString(message.getContent());
            Linkify.addLinks(linked, Linkify.WEB_URLS | Linkify.EMAIL_ADDRESSES);
            text = linked;
        } else text = formattedReply(message.getContent());
        BUBBLES.put(key, text);
        return text;
    }

    private static CharSequence formattedReply(String content) {
        ArcReplyFormat reply = ArcReplyFormat.parse(content);
        SpannableString styled = new SpannableString(reply.text);
        for (ArcReplyFormat.Style style : reply.styles) {
            Object span;
            switch (style.kind) {
                case "bold": span = new StyleSpan(Typeface.BOLD); break;
                case "italic": span = new StyleSpan(Typeface.ITALIC); break;
                case "code": span = new TypefaceSpan("monospace"); break;
                case "link": span = new URLSpan(style.url); break;
                default: continue;
            }
            styled.setSpan(span, style.start, style.end, Spannable.SPAN_EXCLUSIVE_EXCLUSIVE);
        }
        return styled;
    }

    EditText field(String hint, boolean password) {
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

    Button button(String label) {
        Button button = new Button(this);
        button.setText(label);
        button.setTransformationMethod(null);
        button.setAllCaps(false);
        button.setTextSize(14);
        button.setMinHeight(dp(48));
        button.setTextColor(ui.onSurface);
        button.setBackground(rippleBackground(ui.surfaceContainer, 20));
        ArcMotion.press(button);
        return button;
    }

    Button iconButton(String label, int icon, int color) {
        Button button = button("");
        button.setContentDescription(label);
        button.setMinWidth(dp(48));
        button.setPadding(dp(12), dp(12), dp(12), dp(12));
        setButtonIcon(button, icon, color);
        button.setBackground(rippleBackground(ui.surfaceContainer, 24));
        return button;
    }

    private void setButtonIcon(Button button, int icon, int color) {
        android.graphics.drawable.Drawable drawable = getDrawable(icon).mutate();
        drawable.setTint(color);
        drawable.setBounds(0, 0, dp(24), dp(24));
        button.setCompoundDrawables(drawable, null, null, null);
    }

    int dp(int value) { return (int) (value * getResources().getDisplayMetrics().density); }

    private void saveSettings(boolean expandedHandoffs) {
        try {
            if (!slackTokenField.isEnabled()) return;
            boolean slackEnabled = slackOptIn.isChecked();
            String channel = slackChannelField.getText().toString().trim();
            String hermes = slackHermesField.getText().toString().trim();
            String boris = slackBorisField.getText().toString().trim();
            if (slackEnabled && (!SlackTaskClient.validChannel(channel) || !SlackTaskClient.validMember(hermes)
                    || !SlackTaskClient.validMember(boris) || hermes.equals(boris))) {
                Toast.makeText(this, "Enter a Slack channel ID and distinct member IDs for Hermes and Boris.", Toast.LENGTH_LONG).show();
                return;
            }
            String enteredKey = apiKeyField.getText().toString().trim();
            if (secrets == null) secrets = new SecretStore(this);
            if (!enteredKey.isEmpty()) secrets.put("openrouter_key", enteredKey);
            boolean settingsSaved = prefs.edit().putString("model", modelField.getText().toString().trim())
                    .putString("slack_channel", channel)
                    .putString("slack_public_channel", slackEnabled && slackPublicOptIn.isChecked() ? channel : "")
                    .putString("slack_expanded_channel", slackEnabled && expandedHandoffs ? channel : "")
                    .putString("slack_hermes_member", hermes).putString("slack_boris_member", boris)
                    .putBoolean("slack_delegation_enabled", slackEnabled).commit();
            if (!settingsSaved) throw new IllegalStateException("Settings could not be written to device storage.");
            apiKeyField.setText("");
            String slackToken = slackTokenField.getText().toString().trim();
            if (slackToken.isEmpty()) {
                Toast.makeText(this, "Settings saved.", Toast.LENGTH_SHORT).show();
            } else {
                slackTokenField.setEnabled(false);
                worker.execute(() -> {
                    String message;
                    try {
                        new SlackClient(this, secrets).connectWithBotToken(slackToken);
                        message = "Settings saved. Arc's Slack bot token was verified.";
                    } catch (Exception failure) {
                        message = "Settings saved, but Slack could not verify the new Arc bot token.";
                    }
                    String notice = message;
                    runOnUiThread(() -> {
                        if (isDestroyed()) return;
                        slackTokenField.setText("");
                        slackTokenField.setEnabled(true);
                        Toast.makeText(this, notice, Toast.LENGTH_LONG).show();
                    });
                });
            }
        } catch (Exception error) {
            Toast.makeText(this, "Could not save settings.", Toast.LENGTH_LONG).show();
        }
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleWakeIntent(intent);
        openChannelFrom(intent);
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
        } else {
            registerReceiver(wakeWordReceiver, filter,
                    "dev.horizon.voice.permission.INTERNAL", null);
        }
        wakeReceiverRegistered = true;
        ArcTaskService.watch(taskChanged);
        activityResumed = true;
        updateTaskUi();
        restoreLatestConversation();
        updateWakeWordButton();
        showWhatArcOpened();
        continueVoiceChat();
        if (ArcTaskService.isActive() || voiceChat) return;
        if (wakeSpeechPending) {
            wakeSpeechPending = false;
            startVoiceChat();
        } else if (prefs.getBoolean("wake_enabled", false)
                && !WakeWordService.isActive()
                && !wakeGreetingPending) {
            startWakeWordService(false);
        }
    }

    @Override protected void onPause() {
        activityResumed = false;
        if (wakeReceiverRegistered) {
            unregisterReceiver(wakeWordReceiver);
            ArcTaskService.watch(null);
            wakeReceiverRegistered = false;
        }
        super.onPause();
    }

    @Override protected void onStop() {
        // The microphone never stays open behind another app. A reply already on its way is still read out.
        if (voiceChat) endVoiceChat(false);
        else if (speech != null) {
            speech.destroy();
            speech = null;
            setListening(false);
            releaseSpeechAudioRoute();
            setStatus("");
        }
        super.onStop();
    }

    private void handleWakeIntent(Intent intent) {
        String token = intent == null ? null : intent.getStringExtra(EXTRA_WAKE_WORD_TRIGGERED);
        if (token == null || !prefs.getBoolean("wake_enabled", false) || !token.equals(prefs.getString("wake_token", null))) return;
        prefs.edit().remove("wake_token").apply();
        boolean greetingSpoken = intent.getBooleanExtra(EXTRA_WAKE_GREETING_SPOKEN, false);
        intent.removeExtra(EXTRA_WAKE_WORD_TRIGGERED);
        intent.removeExtra(EXTRA_WAKE_GREETING_SPOKEN);
        NotificationManager notifications = getSystemService(NotificationManager.class);
        if (notifications != null) notifications.cancel(411);
        if (greetingSpoken) listenAfterWakeGreeting();
        else greetAndListen();
    }

    /** The wake word opens voice chat, so Arc answers aloud and keeps listening for what comes next. */
    private void listenAfterWakeGreeting() {
        if (activityResumed) startVoiceChat();
        else wakeSpeechPending = true;
    }

    private void greetAndListen() {
        wakeGreetingPending = true;
        setStatus("Arc heard you. Say your request after the greeting.");
        routeToBluetoothIfAvailable();
        greeting = ArcVoice.speak(this, WakeWordPhrase.GREETING, () -> {
            wakeGreetingPending = false;
            if (!isDestroyed()) listenAfterWakeGreeting();
        });
    }

    private void toggleWakeWord() {
        if (prefs.getBoolean("wake_enabled", false)) {
            prefs.edit().putBoolean("wake_enabled", false).apply();
            WakeWordService.stop(this);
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
        startWakeWordService(true);
    }

    private void startWakeWordService(boolean announce) {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            prefs.edit().putBoolean("wake_enabled", false).apply();
            updateWakeWordButton();
            setStatus("Microphone permission was removed. Re-enable it to listen for Arc.");
            return;
        }
        NotificationManager notifications = getSystemService(NotificationManager.class);
        if (notifications == null || !notifications.areNotificationsEnabled()) {
            prefs.edit().putBoolean("wake_enabled", false).apply();
            updateWakeWordButton();
            setStatus("Enable Arc notifications before turning on wake-word listening.");
            return;
        }
        try {
            prefs.edit().putBoolean("wake_enabled", true).apply();
            WakeWordService.start(this);
            updateWakeWordButton();
            if (announce) setStatus("Listening locally for Arc. Use the notification to stop.");
        } catch (RuntimeException error) {
            prefs.edit().putBoolean("wake_enabled", false).apply();
            updateWakeWordButton();
            setStatus("Could not start Arc's wake-word listener: " + error.getMessage());
        }
    }

    private void resumeWakeWordIfEnabled() {
        if (ArcTaskService.isActive() || voiceChat) return;
        if (!prefs.getBoolean("wake_enabled", false)) return;
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            prefs.edit().putBoolean("wake_enabled", false).apply();
            updateWakeWordButton();
            setStatus("Microphone permission was removed. Re-enable it to listen for Arc.");
            return;
        }
        if (!activityResumed && !WakeWordService.isActive()) return;
        startWakeWordService(false);
    }

    /** Does on screen what the user told Arc to do in the app, once Arc has answered. */
    private void showWhatArcOpened() {
        updateWakeWordButton();
        if (!activityResumed || ArcTaskService.isActive()) return;
        for (ArcAppActions.Screen screen : ArcAppActions.takeScreens()) {
            switch (screen) {
                case WAKE_PERMISSIONS:
                    endVoiceChat(false);
                    if (!prefs.getBoolean("wake_enabled", false)) toggleWakeWord();
                    break;
                case END_VOICE: endVoiceChat(false); break;
                case SETTINGS:
                    endVoiceChat(false);
                    setSettingsOpen(true);
                    break;
                case DICTATE: if (!voiceChat) startSpeechInput(); break;
                case VOICE: startVoiceChat(); break;
            }
        }
    }

    /** Shows settings changed since the fields were filled in, so saving the page can't bring the old ones back. */
    private void refreshSettingsFields() {
        refresh(modelField, prefs.getString("model", ArcTaskService.DEFAULT_MODEL));
        String channel = prefs.getString("slack_channel", "");
        refresh(slackChannelField, channel);
        refresh(slackHermesField, prefs.getString("slack_hermes_member", ""));
        refresh(slackBorisField, prefs.getString("slack_boris_member", ""));
        refresh(slackOptIn, prefs.getBoolean("slack_delegation_enabled", false));
        refresh(slackPublicOptIn, !channel.isEmpty() && channel.equals(prefs.getString("slack_public_channel", "")));
        refresh(slackExpandedOptIn, !channel.isEmpty() && channel.equals(prefs.getString("slack_expanded_channel", "")));
    }

    // The tag is the saved value last shown, so what the user typed but hasn't saved stays.
    private static void refresh(EditText field, String saved) {
        if (field.getTag() != null && !saved.equals(field.getTag())) field.setText(saved);
        field.setTag(saved);
    }

    private static void refresh(android.widget.CheckBox box, boolean saved) {
        if (box.getTag() != null && !box.getTag().equals(saved)) box.setChecked(saved);
        box.setTag(saved);
    }

    private void updateWakeWordButton() {
        if (wakeWordButton == null || prefs == null) return;
        boolean enabled = prefs.getBoolean("wake_enabled", false);
        wakeWordButton.setText(enabled ? "Turn off wake word" : "Turn on wake word");
        wakeWordButton.setContentDescription(enabled
                ? "Stop listening for Arc" : "Start listening for Arc");
        wakeWordButton.setSelected(enabled);
        wakeWordButton.setBackground(rippleBackground(
                enabled ? ui.wakeActive : ui.surfaceContainer, 24));
        wakeWordButton.setTextColor(enabled ? ui.primary : ui.onSurfaceVariant);
    }


    private void submitQuestion() {
        String prompt = questionField.getText().toString().trim();
        if (prompt.isEmpty()) { resumeWakeWordIfEnabled(); return; }
        if (prompt.length() > 12000) { setStatus("Shorten the message to 12,000 characters."); return; }
        if (Build.VERSION.SDK_INT >= 33 && !prefs.getBoolean("asked_task_notifications", false)
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            prefs.edit().putBoolean("asked_task_notifications", true).apply();
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQUEST_TASK_NOTIFICATIONS);
            return;
        }
        if (!send(prompt)) return;
        ArcMotion.confirmHaptic(sendButton);
        ArcMotion.kick(sendButton, dp(260), -dp(320));
        questionField.setText("");
    }

    private boolean send(String prompt) {
        if (!ArcTaskService.submit(this, prompt)) {
            setStatus(ArcTaskService.isActive() ? "That's a lot at once. Give me a moment to catch up."
                    : "Could not start Arc. Try again while the app is open.");
            resumeWakeWordIfEnabled();
            return false;
        }
        if (prefs.getBoolean("wake_enabled", false)) WakeWordService.stop(this);
        avatar.wake();
        showSent(prompt);
        restoreLatestConversation();
        return true;
    }

    /** Puts a sent message in the chat right away, before Arc has saved it, and flies it up from the composer. */
    private void showSent(String prompt) {
        sends++;
        View above = rendered.isEmpty() ? null : transcript.getChildAt(rendered.size() - 1);
        float before = above == null ? 0f : onScreen(above);
        long now = System.currentTimeMillis();
        List<ChatMemoryStore.Message> messages = new ArrayList<>(rendered);
        messages.add(new ChatMemoryStore.Message("user", prompt, ArcTaskService.WAITING, ArcTaskService.WAITING + now, now));
        int index = messages.size() - 1;
        addMessageBubble(messages.get(index), index == 0 ? null : messages.get(index - 1), false);
        rendered = messages;
        for (int i = Math.max(0, index - 1); i <= index; i++) shapeBubble(messages, i);
        View sent = transcript.getChildAt(index);
        updateTaskUi();
        // "Seen" and the dots wait for the message to land.
        ArcMotion.enterFrom(tail, 0f, dp(10), 1f, ArcMotion.GENTLE, 240);
        // The new positions are known once the next frame is laid out, so the motion is set up just before it's drawn.
        conversationScroll.getViewTreeObserver().addOnPreDrawListener(new ViewTreeObserver.OnPreDrawListener() {
            @Override public boolean onPreDraw() {
                conversationScroll.getViewTreeObserver().removeOnPreDrawListener(this);
                finishScrollToLatest(false);
                if (!ArcMotion.enabled() || sent.getParent() != transcript) return true;
                // What was already there slides up from where it was.
                float limit = conversationScroll.getHeight() / 3f;
                float slide = above == null || above.getParent() != transcript ? 0f
                        : Math.max(-limit, Math.min(limit, before - onScreen(above) + transcript.getTranslationY()));
                transcript.setTranslationY(slide);
                ArcMotion.y(transcript).spec(ArcMotion.SEND).to(0f);
                // The message starts half behind the composer, so it's on screen from the first frame.
                float rise = conversationScroll.getHeight() - onScreen(sent) - Math.min(sent.getHeight(), dp(96)) / 2f;
                sent.setPivotX(sent.getWidth());
                sent.setPivotY(0f);
                sent.setTranslationY(rise);
                ArcMotion.y(sent).spec(ArcMotion.SEND).to(0f);
                sent.setScaleX(.9f);
                sent.setScaleY(.9f);
                ArcMotion.scale(sent).spec(ArcMotion.SEND).to(1f);
                return true;
            }
        });
        conversationScroll.invalidate();
    }

    /** Where a message is drawn, measured from the top of the chat area. */
    private float onScreen(View message) {
        return message.getTop() + transcript.getTop() - conversationScroll.getScrollY() + transcript.getTranslationY();
    }

    private void startSpeechInput() {
        if (ArcTaskService.isActive()) {
            if (ArcTaskService.channel() != channel) {
                setStatus("I'm still working in " + channelName(ArcTaskService.channel()) + ". You can type here meanwhile.");
            }
            return;
        }
        if (!SpeechRecognizer.isRecognitionAvailable(this)) {
            releaseSpeechAudioRoute();
            if (voiceChat) endVoiceChat(false);
            setStatus("Speech recognition is unavailable on this phone.");
            resumeWakeWordIfEnabled();
            return;
        }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            speechPermissionPending = true;
            releaseSpeechAudioRoute();
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQUEST_AUDIO);
            return;
        }
        if (android.os.Build.VERSION.SDK_INT >= 31 && !bluetoothPermissionDenied
                && checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.BLUETOOTH_CONNECT}, REQUEST_BLUETOOTH);
            return;
        }
        // The wake listener would hold the microphone and could fire on "Arc" in the middle of a request.
        if (prefs.getBoolean("wake_enabled", false)) WakeWordService.stop(this);
        try {
            if (voiceChat) showVoiceState(ArcAvatarView.LISTENING, "");
            routeToBluetoothIfAvailable();
            if (speech != null) { speech.destroy(); speech = null; }
            speech = SpeechRecognizer.createSpeechRecognizer(this);
            speech.setRecognitionListener(new RecognitionListener() {
                @Override public void onReadyForSpeech(Bundle params) {
                    setListening(true);
                    setStatus("Listening…");
                }
                @Override public void onBeginningOfSpeech() { }
                @Override public void onRmsChanged(float rmsdB) { (voiceChat ? voiceOrb : avatar).setRms(rmsdB); }
                @Override public void onBufferReceived(byte[] buffer) { }
                @Override public void onEndOfSpeech() {
                    setListening(false);
                    avatar.setState(ArcAvatarView.THINKING);
                    if (voiceChat) voiceOrb.setState(ArcAvatarView.THINKING);
                    setStatus("Thinking…");
                }
                @Override public void onError(int error) {
                    setListening(false);
                    releaseSpeechAudioRoute();
                    if (voiceChat) { heardNothing(error); return; }
                    setStatus("Speech recognition stopped (" + error + "). Try again.");
                    resumeWakeWordIfEnabled();
                }
                @Override public void onResults(Bundle results) {
                    setListening(false);
                    releaseSpeechAudioRoute();
                    List<String> values = results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
                    if (voiceChat) {
                        heard(ArcVoiceChat.pick(values, ArcAppActions.channelNames(MainActivity.this)));
                    } else if (values != null && !values.isEmpty()) {
                        questionField.setText(values.get(0));
                        submitQuestion();
                    } else {
                        setStatus("I didn't catch that. Try again.");
                        resumeWakeWordIfEnabled();
                    }
                }
                @Override public void onPartialResults(Bundle partial) {
                    List<String> values = partial.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
                    if (voiceChat && values != null && !values.isEmpty()) voiceCaption.setText(values.get(0));
                }
                @Override public void onEvent(int eventType, Bundle params) { }
            });
            Intent intent = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault().toLanguageTag());
            intent.putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 5);
            if (Build.VERSION.SDK_INT >= 33) {
                intent.putStringArrayListExtra(RecognizerIntent.EXTRA_BIASING_STRINGS,
                        ArcVoiceChat.vocabulary(ArcAppActions.channelNames(this)));
            }
            intent.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, voiceChat);
            speech.startListening(intent);
        } catch (Exception error) {
            releaseSpeechAudioRoute();
            if (voiceChat) { restVoiceChat("The microphone didn't start. Tap to try again."); return; }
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
            if (granted) startWakeWordService(true);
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
            if (voiceChat) endVoiceChat(false);
            setStatus("Microphone permission is needed for voice questions.");
        }
    }

    private void buildVoicePanel() {
        if (voiceOrb != null) return;
        voicePanel.addView(new View(this), new LinearLayout.LayoutParams(1, 0, 1));
        voiceOrb = new ArcAvatarView(this);
        voiceOrb.setId(R.id.voice_chat_orb);
        voiceOrb.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_YES);
        voiceOrb.setOnClickListener(v -> tapVoiceOrb());
        int orb = dp(getResources().getConfiguration().screenHeightDp < 480 ? 120 : 240);
        voicePanel.addView(voiceOrb, new LinearLayout.LayoutParams(orb, orb));
        voiceState = new TextView(this);
        voiceState.setTextColor(ui.primary);
        voiceState.setTextSize(15);
        voiceState.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams stateSize = new LinearLayout.LayoutParams(-1, -2);
        stateSize.topMargin = dp(12);
        voicePanel.addView(voiceState, stateSize);
        voiceCaption = new TextView(this);
        voiceCaption.setTextColor(ui.onSurface);
        voiceCaption.setTextSize(20);
        voiceCaption.setLineSpacing(dp(4), 1f);
        voiceCaption.setGravity(Gravity.CENTER_HORIZONTAL);
        voiceCaption.setMaxLines(6);
        voiceCaption.setEllipsize(android.text.TextUtils.TruncateAt.END);
        LinearLayout.LayoutParams captionSize = new LinearLayout.LayoutParams(-1, 0, 1);
        captionSize.topMargin = dp(16);
        voicePanel.addView(voiceCaption, captionSize);
        Button end = button("End voice chat");
        end.setId(R.id.voice_chat_end);
        end.setOnClickListener(v -> endVoiceChat(true));
        LinearLayout.LayoutParams endSize = new LinearLayout.LayoutParams(-2, dp(52));
        endSize.topMargin = dp(12);
        voicePanel.addView(end, endSize);
    }

    private void startVoiceChat() {
        if (voiceChat) return;
        if (ArcTaskService.isActive() && ArcTaskService.speaking() == null) {
            releaseSpeechAudioRoute();
            setStatus("Arc is still working on your last message.");
            return;
        }
        buildVoicePanel();
        voiceChat = true;
        voiceSilences = 0;
        voiceAwaitingReply = false;
        android.view.inputmethod.InputMethodManager keyboard =
                getSystemService(android.view.inputmethod.InputMethodManager.class);
        if (keyboard != null) keyboard.hideSoftInputFromWindow(page.getWindowToken(), 0);
        page.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS);
        // Nor may a hardware keyboard reach the chat underneath.
        page.setDescendantFocusability(ViewGroup.FOCUS_BLOCK_DESCENDANTS);
        questionField.clearFocus();
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        // Rotating would recreate the screen mid-conversation.
        setRequestedOrientation(android.content.pm.ActivityInfo.SCREEN_ORIENTATION_LOCKED);
        updateVoiceBack(true);
        voicePanel.setVisibility(View.VISIBLE);
        ArcMotion.enterFrom(voiceOrb, 0f, dp(24), .5f, ArcMotion.BOUNCY, 0);
        showVoiceState(ArcAvatarView.IDLE, "");
        ArcVoice.preload(this);
        if (ArcTaskService.isActive()) {
            // Arc is reading the last reply: stop it, then listen once the turn has closed.
            voiceAwaitingReply = true;
            ArcTaskService.hush(this);
        } else listenInVoiceChat();
    }

    private void endVoiceChat(boolean silence) {
        if (!voiceChat) return;
        voiceChat = false;
        voiceAwaitingReply = false;
        mainHandler.removeCallbacks(voiceListen);
        if (speech != null) { speech.destroy(); speech = null; }
        setListening(false);
        releaseSpeechAudioRoute();
        if (silence) ArcTaskService.hush(this);
        updateVoiceBack(false);
        getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        setRequestedOrientation(android.content.pm.ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED);
        page.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_AUTO);
        page.setDescendantFocusability(ViewGroup.FOCUS_BEFORE_DESCENDANTS);
        voicePanel.setVisibility(View.GONE);
        updateTaskUi();
        scrollToLatest(false);
        resumeWakeWordIfEnabled();
    }

    private void listenInVoiceChat() {
        mainHandler.removeCallbacks(voiceListen);
        if (!voiceChat || ArcTaskService.isActive()) return;
        if (!activityResumed) { voiceAwaitingReply = true; return; }  // onResume listens again.
        ArcVoice.preload(this);
        startSpeechInput();
    }

    /** Follows the turn: shows what Arc is saying, then opens the microphone when it has finished. */
    private void continueVoiceChat() {
        if (!voiceChat || !voiceAwaitingReply) return;
        String sentence = ArcTaskService.speaking();
        if (sentence != null && !sentence.isEmpty()) showVoiceState(ArcAvatarView.SPEAKING, sentence);
        if (ArcTaskService.isActive() || !activityResumed) return;
        voiceAwaitingReply = false;
        listenInVoiceChat();
    }

    private void heard(String text) {
        if (text.isEmpty()) { heardNothing(SpeechRecognizer.ERROR_NO_MATCH); return; }
        voiceSilences = 0;
        if (ArcVoiceChat.endsChat(text)) { endVoiceChat(true); return; }
        showVoiceState(ArcAvatarView.THINKING, text);
        if (!ArcTaskService.submit(this, text, true)) {
            // Keep the words, after anything already typed.
            String draft = questionField.getText().toString().trim();
            questionField.setText(draft.isEmpty() ? text : draft + "\n" + text);
            restVoiceChat("Arc couldn't start. Your words are in the message box.");
            return;
        }
        voiceAwaitingReply = true;
        updateTaskUi();
    }

    private void heardNothing(int error) {
        if (error == SpeechRecognizer.ERROR_NETWORK || error == SpeechRecognizer.ERROR_NETWORK_TIMEOUT
                || error == SpeechRecognizer.ERROR_SERVER) {
            restVoiceChat("Speech recognition can't connect. Tap to try again.");
        } else if (++voiceSilences >= ArcVoiceChat.MAX_SILENT) {
            restVoiceChat(prefs.getBoolean("wake_enabled", false) ? "Say “Arc” when you want to talk" : "Tap when you want to talk");
        } else {
            // The recognizer reports busy if it is reopened inside its own callback.
            mainHandler.postDelayed(voiceListen, 250);
        }
    }

    private void restVoiceChat(String message) {
        voiceSilences = 0;
        if (prefs.getBoolean("wake_enabled", false)) {
            // Resting would leave nothing listening, so close voice chat and wait for "Arc" again.
            endVoiceChat(false);
            setStatus(message);
            return;
        }
        showVoiceState(ArcAvatarView.IDLE, "");
        voiceState.setText(message);
        voiceOrb.setContentDescription(message);
    }

    private void tapVoiceOrb() {
        ArcMotion.tickHaptic(voiceOrb);
        if (ArcTaskService.speaking() != null) ArcTaskService.hush(this);
        else if (ArcTaskService.isActive()) {
            // Drop this question: stop at the next step, and don't read the outcome aloud.
            voiceState.setText("Stopping");
            ArcTaskService.hush(this);
            ArcTaskService.cancel(this);
        } else if (!listening) listenInVoiceChat();
    }

    private void showVoiceState(int state, String caption) {
        voiceOrb.setState(state);
        String label = state == ArcAvatarView.LISTENING ? "Listening"
                : state == ArcAvatarView.THINKING ? "Thinking. Tap to cancel"
                : state == ArcAvatarView.SPEAKING ? "Tap to interrupt" : "";
        voiceState.setText(label);
        voiceOrb.setContentDescription(label.isEmpty() ? "Arc" : label);
        voiceCaption.setText(caption);
    }

    private void setStatus(String value) {
        if (status == null) return;
        boolean show = value != null && !value.isEmpty() && !value.equals("Ready");
        boolean follow = !conversationScroll.canScrollVertically(1);
        boolean changed = !android.text.TextUtils.equals(status.getText(), value);
        if (changed) status.setText(value);
        ArcMotion.show(status, show, dp(3));
        if (changed && follow && !settingsOpen) scrollToLatest(false);
        if (changed && show && settingsOpen && !ArcTaskService.isActive()) {
            Toast.makeText(this, value, Toast.LENGTH_SHORT).show();
        }
        String normalized = value == null ? "" : value.toLowerCase(Locale.ROOT);
        status.setTextColor(normalized.contains("failed") || normalized.contains("could not")
                || normalized.contains("error") ? ui.error
                : normalized.contains("listening") || normalized.contains("thinking")
                || normalized.contains("asking") || normalized.contains("sending")
                ? ui.primary : ui.onSurfaceVariant);
    }

    static final class UiPalette {
        final int primary = 0xffff886f;
        final int coralTop = 0xffa73d2e;
        final int coralBottom = 0xffc04f40;
        final int onPrimary = 0xff21100d;
        final int wakeActive = 0xff53302a;
        final int secondaryContainer = 0xff242424;
        final int onSecondaryContainer = 0xfffaf7f6;
        final int surface = 0xff000000;
        final int surfaceContainer = 0xff2b2b2b;
        final int onSurface = 0xfffaf7f6;
        final int onSurfaceVariant = 0xffbcb6b4;
        final int outline = 0xff484442;
        final int focusOutline = 0xffce7768;
        final int ripple = 0x38ffffff;
        final int error = 0xffffb4ab;
    }

    @Override protected void onDestroy() {
        if (wakeReceiverRegistered) {
            unregisterReceiver(wakeWordReceiver);
            ArcTaskService.watch(null);
            wakeReceiverRegistered = false;
        }
        mainHandler.removeCallbacksAndMessages(null);
        if (speech != null) speech.destroy();
        releaseSpeechAudioRoute();
        ArcVoice.stop(greeting);
        worker.shutdownNow();
        if (memory != null) memory.close();
        super.onDestroy();
    }
}
