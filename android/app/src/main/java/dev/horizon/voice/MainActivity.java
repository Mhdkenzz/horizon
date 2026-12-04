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
import android.view.inputmethod.EditorInfo;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.Spinner;
import android.widget.TextView;
import android.widget.Toast;
import android.text.method.LinkMovementMethod;

import org.json.JSONArray;
import org.json.JSONObject;

import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Collections;
import java.util.LinkedHashSet;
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
    private TextToSpeech tts;
    private SpeechRecognizer speech;
    private TextView status;
    private TextView transcript;
    private EditText apiKeyField;
    private EditText modelField;
    private EditText clientIdField;
    private EditText channelField;
    private EditText horizonIdField;
    private EditText borisIdField;
    private EditText questionField;
    private Spinner destination;
    private Button sendButton;
    private Button micButton;
    private boolean speechPermissionPending;
    private boolean bluetoothPermissionDenied;
    private String previousAnswer = "";

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().setStatusBarColor(0xff101827);
        getWindow().setNavigationBarColor(0xff101827);
        prefs = getSharedPreferences("settings", MODE_PRIVATE);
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
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(dp(20), dp(24), dp(20), dp(28));
        page.setBackgroundColor(0xff101827);
        scroll.addView(page);

        TextView title = new TextView(this);
        title.setText("Horizon Voice");
        title.setTextSize(30);
        title.setTextColor(0xfff4f7fb);
        title.setTypeface(null, 1);
        page.addView(title);

        TextView intro = new TextView(this);
        intro.setText("Ask the OpenRouter assistant, search the web, or bring Horizon and Boris into Slack.");
        intro.setTextColor(0xffb8c4d4);
        intro.setTextSize(15);
        intro.setPadding(0, dp(6), 0, dp(16));
        page.addView(intro);

        TextView settingsTitle = section("One-time setup");
        page.addView(settingsTitle);
        apiKeyField = field("OpenRouter API key (saved encrypted on this phone)", true);
        page.addView(apiKeyField);
        modelField = field("OpenRouter model", false);
        modelField.setText(prefs.getString("model", "openai/gpt-5.2"));
        page.addView(modelField);
        clientIdField = field("Slack mobile OAuth client ID", false);
        clientIdField.setText(prefs.getString("slack_client_id", ""));
        page.addView(clientIdField);
        channelField = field("Slack bridge channel ID", false);
        channelField.setText(prefs.getString("slack_channel", ""));
        page.addView(channelField);
        horizonIdField = field("Horizon Slack member ID", false);
        horizonIdField.setText(prefs.getString("horizon_user_id", ""));
        page.addView(horizonIdField);
        borisIdField = field("Boris Slack member ID", false);
        borisIdField.setText(prefs.getString("boris_user_id", ""));
        page.addView(borisIdField);

        Button save = button("Save settings");
        save.setOnClickListener(v -> saveSettings());
        page.addView(save);

        Button connect = button("Connect Slack");
        connect.setOnClickListener(v -> beginSlackLogin());
        page.addView(connect);

        TextView routeTitle = section("Who should answer?");
        routeTitle.setPadding(0, dp(22), 0, dp(7));
        page.addView(routeTitle);
        destination = new Spinner(this);
        ArrayAdapter<String> adapter = new ArrayAdapter<>(this, android.R.layout.simple_spinner_item,
                Arrays.asList("OpenRouter assistant", "Horizon in Slack", "Boris in Slack", "Horizon and Boris"));
        adapter.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item);
        destination.setAdapter(adapter);
        page.addView(destination);

        TextView chatTitle = section("Ask");
        chatTitle.setPadding(0, dp(22), 0, dp(7));
        page.addView(chatTitle);
        questionField = field("Type a question or use the mic", false);
        questionField.setMinLines(2);
        questionField.setMaxLines(4);
        questionField.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE | InputType.TYPE_CAP_SENTENCES);
        questionField.setImeOptions(EditorInfo.IME_ACTION_SEND);
        page.addView(questionField);

        LinearLayout actions = new LinearLayout(this);
        actions.setOrientation(LinearLayout.HORIZONTAL);
        micButton = button("🎙 Speak");
        sendButton = button("Ask");
        actions.addView(micButton, new LinearLayout.LayoutParams(0, dp(52), 1));
        actions.addView(sendButton, new LinearLayout.LayoutParams(0, dp(52), 1));
        page.addView(actions);
        micButton.setOnClickListener(v -> startSpeechInput());
        sendButton.setOnClickListener(v -> submitQuestion());
        questionField.setOnEditorActionListener((view, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_SEND) { submitQuestion(); return true; }
            return false;
        });

        status = new TextView(this);
        status.setTextColor(0xff8fd4c2);
        status.setTextSize(14);
        status.setPadding(0, dp(10), 0, dp(10));
        status.setText(prefs.getBoolean("slack_connected", false) ? "Slack connected" : "Not connected to Slack");
        page.addView(status);
        transcript = new TextView(this);
        transcript.setTextColor(0xffe7edf5);
        transcript.setTextSize(16);
        transcript.setTextIsSelectable(true);
        transcript.setAutoLinkMask(Linkify.WEB_URLS);
        transcript.setLinksClickable(true);
        transcript.setMovementMethod(LinkMovementMethod.getInstance());
        transcript.setPadding(0, dp(5), 0, 0);
        page.addView(transcript);
        setContentView(scroll);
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
        button.setTextAllCaps(false);
        button.setTextColor(0xff101827);
        button.setBackgroundTintList(android.content.res.ColorStateList.valueOf(0xff89d7c1));
        return button;
    }

    private int dp(int value) { return (int) (value * getResources().getDisplayMetrics().density); }

    private void saveSettings() {
        try {
            String enteredKey = apiKeyField.getText().toString().trim();
            if (!enteredKey.isEmpty()) secrets.put("openrouter_key", enteredKey);
            apiKeyField.setText("");
            prefs.edit()
                    .putString("model", modelField.getText().toString().trim())
                    .putString("slack_client_id", clientIdField.getText().toString().trim())
                    .putString("slack_channel", channelField.getText().toString().trim())
                    .putString("horizon_user_id", horizonIdField.getText().toString().trim())
                    .putString("boris_user_id", borisIdField.getText().toString().trim())
                    .apply();
            setStatus("Settings saved. OpenRouter key is encrypted on this phone.");
        } catch (Exception error) {
            setStatus("Could not save settings: " + error.getMessage());
        }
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
        String verifier = "";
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
                runOnUiThread(() -> setStatus("Slack connected. Your Slack session is encrypted on this phone."));
            } catch (Exception error) { runOnUiThread(() -> setStatus("Slack sign-in failed: " + error.getMessage())); }
        });
    }

    private void submitQuestion() {
        String prompt = questionField.getText().toString().trim();
        if (prompt.isEmpty()) return;
        questionField.setText("");
        transcript.append("You: " + prompt + "\n");
        sendButton.setEnabled(false);
        micButton.setEnabled(false);
        int route = destination.getSelectedItemPosition();
        worker.execute(() -> {
            try {
                final String reply;
                if (route == 0) reply = askOpenRouter(prompt);
                else reply = askSlack(prompt, route);
                runOnUiThread(() -> {
                    transcript.append("Assistant: " + reply + "\n\n");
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

    private String askOpenRouter(String prompt) throws Exception {
        String key = secrets.get("openrouter_key");
        String model = prefs.getString("model", "openai/gpt-5.2");
        if (key.isEmpty()) throw new IllegalStateException("Enter your OpenRouter API key in setup and save it once.");
        if (model.trim().isEmpty()) throw new IllegalStateException("Enter an OpenRouter model ID.");
        String answer = OpenRouterClient.ask(key, model, prompt, previousAnswer);
        previousAnswer = answer;
        return answer;
    }

    private String askSlack(String prompt, int route) throws Exception {
        String channel = prefs.getString("slack_channel", "").trim();
        String horizon = prefs.getString("horizon_user_id", "").trim();
        String boris = prefs.getString("boris_user_id", "").trim();
        if (channel.isEmpty()) throw new IllegalStateException("Save the Slack bridge channel ID first.");
        Set<String> expected = new LinkedHashSet<>();
        String mentions;
        if (route == 1) { if (horizon.isEmpty()) throw new IllegalStateException("Enter Horizon's Slack member ID."); expected.add(horizon); mentions = horizon; }
        else if (route == 2) { if (boris.isEmpty()) throw new IllegalStateException("Enter Boris's Slack member ID."); expected.add(boris); mentions = boris; }
        else {
            if (horizon.isEmpty() || boris.isEmpty()) throw new IllegalStateException("Enter both Horizon and Boris Slack member IDs.");
            expected.add(horizon); expected.add(boris); mentions = horizon + "> <@" + boris;
        }
        String rootTs = slack.postQuestion(channel, mentions, prompt);
        List<String> answers = slack.waitForReplies(channel, rootTs, expected, 90000, null);
        StringBuilder result = new StringBuilder();
        for (int i = 0; i < answers.size(); i++) {
            if (result.length() > 0) result.append("\n\n");
            result.append(answers.get(i));
        }
        return result.toString();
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
        super.onDestroy();
    }
}
