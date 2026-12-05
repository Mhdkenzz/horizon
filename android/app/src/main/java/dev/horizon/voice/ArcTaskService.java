package dev.horizon.voice;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.media.AudioAttributes;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import android.speech.tts.Voice;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** Owns the turn, progress and local voice independently of the Activity. */
public final class ArcTaskService extends Service {
    static final String CHANGED = "dev.horizon.voice.ARC_TASK_CHANGED";
    private static final String CANCEL = "dev.horizon.voice.ARC_TASK_CANCEL";
    private static final String CHANNEL = "arc_activity";
    private static final int PROGRESS_ID = 420;
    private static final int RESULT_ID = 421;
    private static volatile boolean active;
    private static String activeTurn = "";
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());
    private final AtomicBoolean cancelled = new AtomicBoolean();
    private final Map<ArcOrchestrator.Job, Update> jobs = new LinkedHashMap<>();
    private SharedPreferences journal;
    private NotificationManager notifications;
    private TextToSpeech tts;
    private int turnStartId;
    private boolean ending;
    private boolean answerSaved;

    static SharedPreferences journal(Context context) {
        return context.getSharedPreferences("arc_task_journal", MODE_PRIVATE);
    }

    static boolean isActive() { return active; }

    // Only called by an Activity on the main thread. Never dispatch twice on recreation.
    static boolean submit(Context context, String prompt) {
        if (active) return false;
        active = true;
        activeTurn = UUID.randomUUID().toString();
        try {
            context.startForegroundService(new Intent(context, ArcTaskService.class)
                    .putExtra("turn", activeTurn).putExtra("prompt", prompt));
            return true;
        } catch (RuntimeException unavailable) {
            active = false;
            return false;
        }
    }

    static void cancel(Context context) {
        if (active) context.startService(cancelIntent(context));
    }

    private static Intent cancelIntent(Context context) {
        return new Intent(context, ArcTaskService.class).setAction(CANCEL)
                .setData(Uri.fromParts("arc-task", activeTurn, null));
    }

    @Override public void onCreate() {
        super.onCreate();
        journal = journal(this);
        notifications = getSystemService(NotificationManager.class);
        notifications.createNotificationChannel(new NotificationChannel(CHANNEL, "Arc activity", NotificationManager.IMPORTANCE_LOW));
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && CANCEL.equals(intent.getAction())) {
            if (turnStartId != 0) {
                turnStartId = startId;
                if (ending) stopSelf(startId);
                else if (intent.getData() != null && activeTurn.equals(intent.getData().getSchemeSpecificPart())) {
                    cancelled.set(true);
                }
            } else {
                stopSelf(startId);
            }
            return START_NOT_STICKY;
        }
        String prompt = intent == null ? null : intent.getStringExtra("prompt");
        if (prompt == null || prompt.trim().isEmpty() || !activeTurn.equals(intent.getStringExtra("turn"))) {
            active = false;
            stopSelf(startId);
            return START_NOT_STICKY;
        }
        turnStartId = startId;
        ending = false;
        answerSaved = false;
        cancelled.set(false);
        notifications.cancel(RESULT_ID);
        try { startProgress("Working on your request", false, false); }
        catch (RuntimeException unavailable) {
            journal.edit().putBoolean("service_failed", true).apply();
            finish();
            return START_NOT_STICKY;
        }
        journal.edit().putBoolean("in_flight", true).putBoolean("service_failed", false).putString("rows", "[]").apply();
        worker.execute(() -> execute(prompt));
        return START_NOT_STICKY;
    }

    private void execute(String prompt) {
        String reply = "Arc couldn't complete the request.";
        boolean saved = false;
        jobs.clear();
        try (ChatMemoryStore memory = new ChatMemoryStore(this)) {
            ArcDelegationSkills.Lessons lessons = loadLessons();
            ArcOrchestrator.Plan plan = ArcDelegationSkills.plan(prompt, lessons);
            saveLessons(lessons);
            ChatMemoryStore.Turn turn = memory.beginTurn(prompt, plan.privateTurn ? "arc-private" : "openrouter",
                    System.currentTimeMillis());
            for (ArcOrchestrator.Job job : plan.jobs) jobs.put(job, Update.of(State.QUEUED, ""));
            publish();
            try {
                if (!plan.jobs.isEmpty()) {
                    reply = ArcOrchestrator.execute(plan, this::delegate, (job, update) -> {
                        jobs.put(job, update);
                        if (update.needsClarification) {
                            lessons.observe(job, update);
                            saveLessons(lessons);
                        }
                        if (update.state == State.ACCEPTED) {
                            // Failure to show the acknowledgement must not interrupt tracking the remote job.
                            try { memory.completeTurn(turn, update.detail, System.currentTimeMillis()); }
                            catch (RuntimeException ignored) { }
                        }
                        publish();
                    }, cancelled::get);
                } else if (plan.reply != null) {
                    reply = plan.reply;
                } else if (plan.lookupFallback != null) {
                    reply = lookup(prompt);
                    if (reply == null) {
                        jobs.put(plan.lookupFallback, Update.of(State.QUEUED, ""));
                        publish();
                        Update result = delegate(plan.lookupFallback, update -> {
                            jobs.put(plan.lookupFallback, update);
                            publish();
                        }, cancelled::get);
                        jobs.put(plan.lookupFallback, result);
                        publish();
                        reply = "Arc couldn't finish the web lookup. " + result.detail;
                    }
                } else {
                    reply = chat(prompt, memory.buildContext(turn, prompt));
                }
            } catch (Exception failure) {
                reply = "Arc couldn't complete the request. Check your connection and settings, then try again.";
            }
            memory.completeTurn(turn, reply, System.currentTimeMillis());
            saved = true;
        } catch (Exception storageFailure) {
            reply = "Arc couldn't save this exchange. Check the laptop before retrying any desktop request.";
        }
        journal.edit().putBoolean("in_flight", false).apply();
        String finalReply = reply;
        boolean finalSaved = saved;
        main.post(() -> {
            answerSaved = finalSaved;
            changed();
            speak(finalReply);
        });
    }

    private String chat(String prompt, ChatMemoryStore.ContextSnapshot context) throws Exception {
        SharedPreferences settings = getSharedPreferences("settings", MODE_PRIVATE);
        String key = new SecretStore(this).get("openrouter_key");
        String model = settings.getString("model", "nvidia/nemotron-3-ultra-550b-a55b:free");
        if (key.isEmpty() || model.trim().isEmpty()) return "Set an OpenRouter API key and model in Settings to chat with Arc.";
        return OpenRouterClient.ask(key, model, prompt, context);
    }

    private String lookup(String prompt) {
        try {
            String key = new SecretStore(this).get("openrouter_key");
            String model = getSharedPreferences("settings", MODE_PRIVATE)
                    .getString("model", "nvidia/nemotron-3-ultra-550b-a55b:free");
            if (!key.isEmpty() && !model.trim().isEmpty()) return OpenRouterClient.lookup(key, model, prompt);
        } catch (Exception unavailable) {
            // Only explicit web lookups use the cloud fallback, without recalled conversation.
        }
        return null;
    }

    private ArcDelegationSkills.Lessons loadLessons() {
        Map<String, String> entries = new LinkedHashMap<>();
        try {
            JSONObject data = new JSONObject(journal.getString("delegation_lessons_v1", "{}"));
            Iterator<String> keys = data.keys();
            while (keys.hasNext()) {
                String key = keys.next();
                entries.put(key, data.getString(key));
            }
        } catch (JSONException unreadable) {
            entries.clear();
        }
        return ArcDelegationSkills.Lessons.restore(entries);
    }

    private void saveLessons(ArcDelegationSkills.Lessons lessons) {
        String snapshot = new JSONObject(lessons.snapshot()).toString();
        if (!snapshot.equals(journal.getString("delegation_lessons_v1", "{}"))) {
            journal.edit().putString("delegation_lessons_v1", snapshot).apply();
        }
    }

    private Update delegate(ArcOrchestrator.Job job, java.util.function.Consumer<Update> progress,
                            java.util.function.BooleanSupplier stop) throws Exception {
        if (!job.capability.desktop()) return ArcOrchestrator.borisBlocked(job);
        if (job.capability == ArcOrchestrator.Capability.DESKTOP_OTHER) {
            return Update.of(State.BLOCKED, "This belongs on the laptop, but Arc can only hand off window placement, opening a named installed app, and checking open apps. Nothing was run.");
        }
        String connection = new SecretStore(this).get("hermes_connection");
        JSONObject config = connection.isEmpty() ? new JSONObject() : new JSONObject(connection);
        String base = config.optString("base");
        String token = config.optString("token");
        if (!HermesTaskClient.validBase(base) || token.isEmpty()) {
            return Update.of(State.BLOCKED, "No private Hermes Runs connection is configured. Add the private laptop gateway in Settings. No desktop task was sent.");
        }
        return new HermesTaskClient(base, token).run(job, progress, stop);
    }

    private void publish() {
        JSONArray rows = new JSONArray();
        boolean running = false;
        for (Map.Entry<ArcOrchestrator.Job, Update> entry : jobs.entrySet()) {
            ArcOrchestrator.Job job = entry.getKey();
            Update update = entry.getValue();
            running |= !update.terminal();
            try {
                rows.put(new JSONObject().put("id", job.id).put("capability", job.capability.name())
                        .put("remote_id", update.remoteId).put("agent", job.capability.agent)
                        .put("state", update.state.name()).put("timeout_ms", job.timeoutMs));
            } catch (JSONException invalid) {
                throw new IllegalStateException("Could not encode Arc task state", invalid);
            }
        }
        journal.edit().putString("rows", rows.toString()).apply();
        boolean pending = running;
        main.post(() -> {
            if (ending) return;
            notifications.notify(PROGRESS_ID, notification(pending ? "Delegated work in progress" : "Working on your request",
                    true, pending));
            changed();
        });
    }

    private void changed() { sendBroadcast(new Intent(CHANGED).setPackage(getPackageName()), "dev.horizon.voice.permission.INTERNAL"); }

    private Notification notification(String text, boolean ongoing, boolean canCancel) {
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder builder = new Notification.Builder(this, CHANNEL)
                .setSmallIcon(android.R.drawable.ic_dialog_info).setContentTitle("Arc").setContentText(text)
                .setContentIntent(open).setOngoing(ongoing).setOnlyAlertOnce(true)
                .setVisibility(Notification.VISIBILITY_PRIVATE).setAutoCancel(!ongoing);
        if (canCancel) {
            PendingIntent stop = PendingIntent.getService(this, 1, cancelIntent(this), PendingIntent.FLAG_IMMUTABLE);
            builder.addAction(new Notification.Action.Builder(null, "Cancel task", stop).build());
            builder.setProgress(0, 0, true);
        }
        return builder.build();
    }

    private void startProgress(String text, boolean canCancel, boolean playback) {
        Notification notification = notification(text, true, canCancel);
        if (Build.VERSION.SDK_INT >= 29) startForeground(PROGRESS_ID, notification, playback
                ? ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK : ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        else startForeground(PROGRESS_ID, notification);
    }

    private void speak(String result) {
        if (ending) return;
        try { startProgress("Reading your result", false, true); }
        catch (RuntimeException unavailable) { finish(); return; }
        main.postDelayed(this::finish, 35_000);
        tts = new TextToSpeech(this, code -> main.post(() -> {
            if (ending) return;
            if (code != TextToSpeech.SUCCESS || !selectOfflineVoice()) { finish(); return; }
            tts.setAudioAttributes(new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build());
            tts.setOnUtteranceProgressListener(new UtteranceProgressListener() {
                @Override public void onStart(String id) { }
                @Override public void onDone(String id) { main.post(ArcTaskService.this::finish); }
                @Override public void onError(String id) { main.post(ArcTaskService.this::finish); }
            });
            String speech = result.replaceAll("\\[([^]]+)]\\((https?://[^)]+)\\)", "$1").replaceAll("https?://\\S+", "");
            if (speech.length() > 1200) speech = speech.substring(0, 1200) + ". See Arc for the full result.";
            if (tts.speak(speech, TextToSpeech.QUEUE_FLUSH, null, "arc-final") == TextToSpeech.ERROR) finish();
        }));
    }

    private boolean selectOfflineVoice() {
        if (tts == null || tts.getVoices() == null) return false;
        Voice voice = tts.getVoice();
        if (voice != null && !voice.isNetworkConnectionRequired()) return true;
        for (Voice candidate : tts.getVoices()) {
            if (!candidate.isNetworkConnectionRequired()
                    && candidate.getLocale().getLanguage().equals(Locale.getDefault().getLanguage())
                    && tts.setVoice(candidate) == TextToSpeech.SUCCESS) return true;
        }
        return false;
    }

    private void finish() {
        if (ending) return;
        ending = true;
        active = false;
        stopForeground(STOP_FOREGROUND_REMOVE);
        notifications.notify(RESULT_ID, notification(answerSaved ? "Result available in Arc" : "Arc couldn't save the result", false, false));
        stopSelf(turnStartId);
        changed();
    }

    @Override public void onTimeout(int startId, int foregroundServiceType) {
        cancelled.set(true);
        finish();
    }

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public void onDestroy() {
        if (!ending) {
            ending = true;
            active = false;
            changed();
        }
        main.removeCallbacksAndMessages(null);
        worker.shutdownNow();
        if (tts != null) { tts.stop(); tts.shutdown(); }
        super.onDestroy();
    }
}
