package dev.horizon.voice;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import android.util.Log;

import com.k2fsa.sherpa.onnx.KeywordSpotter;
import com.k2fsa.sherpa.onnx.KeywordSpotterResult;
import com.k2fsa.sherpa.onnx.OnlineStream;

import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.Locale;

public final class WakeWordService extends Service {
    public static final String ACTION_START = "dev.horizon.voice.action.START_WAKE_WORD";
    public static final String ACTION_STOP = "dev.horizon.voice.action.STOP_WAKE_WORD";
    public static final String ACTION_WAKE_DETECTED = "dev.horizon.voice.action.WAKE_DETECTED";
    public static final String ACTION_LISTENING_ERROR = "dev.horizon.voice.action.WAKE_WORD_ERROR";
    private static final String LISTENING_CHANNEL = "arc_wake_word";
    private static final String WAKE_CHANNEL = "arc_wake_word_events";
    private static final int LISTENING_NOTIFICATION_ID = 410;
    private static final int EVENT_NOTIFICATION_ID = 411;
    private static final int SAMPLE_RATE = 16000;
    private static final String TAG = "WakeWordService";
    private static volatile boolean active;
    // Accessed only on the main thread, by the Activity and the service callbacks.
    private static boolean startPending;
    private static boolean stopPending;

    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private volatile boolean stopRequested;
    private boolean wakeCancelled;  // Main thread only. Stopped by the user or destroyed: a queued wake must not fire.
    private volatile AudioRecord recorder;
    private boolean workerStarted;
    private TextToSpeech tts;
    private boolean ttsReady;
    private boolean ttsFailed;
    private boolean greetingPending;
    private boolean greetingFinished;

    static boolean isActive() { return active; }

    static void start(Context context) {
        // A new start supersedes a deferred stop without queuing another foreground start.
        stopPending = false;
        if (active || startPending) return;
        startPending = true;
        try {
            if (context.startForegroundService(new Intent(context, WakeWordService.class).setAction(ACTION_START)) == null) {
                throw new IllegalStateException("Wake-word service is unavailable.");
            }
        } catch (RuntimeException failure) {
            startPending = false;
            throw failure;
        }
    }

    static void stop(Context context) {
        if (startPending) {
            // Stopping the service now would break the foreground-start contract.
            stopPending = true;
            return;
        }
        context.stopService(new Intent(context, WakeWordService.class));
        active = false;
    }

    @Override public void onCreate() {
        super.onCreate();
        createNotificationChannels();
        tts = new TextToSpeech(this, result -> {
            if (result == TextToSpeech.SUCCESS && tts != null) {
                ttsReady = true;
                tts.setLanguage(Locale.getDefault());
                if (greetingPending) speakWakeGreeting();
            } else {
                ttsFailed = true;
                if (greetingPending) finishWakeGreeting(false);
            }
        });
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? ACTION_START : intent.getAction();
        if (ACTION_STOP.equals(action)) {
            getSharedPreferences("settings", MODE_PRIVATE).edit()
                    .putBoolean("wake_enabled", false).apply();
            active = false;
            stopRequested = true;
            wakeCancelled = true;
            stopAudio();
            stopForeground(STOP_FOREGROUND_REMOVE);
            getSystemService(NotificationManager.class).cancel(EVENT_NOTIFICATION_ID);
            stopSelf(startId);
            return START_NOT_STICKY;
        }
        startPending = false;
        if (stopPending) {
            stopPending = false;
            promoteWithoutMicrophone("Wake-word listening was stopped before it started.");
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf(startId);
            return START_NOT_STICKY;
        }
        if (workerStarted) return START_NOT_STICKY;
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            failForegroundStart("Microphone permission is required to listen for Arc.");
            return START_NOT_STICKY;
        }

        stopRequested = false;
        try {
            Notification listening = buildListeningNotification();
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(LISTENING_NOTIFICATION_ID, listening,
                        ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE);
            } else {
                startForeground(LISTENING_NOTIFICATION_ID, listening);
            }
        } catch (RuntimeException error) {
            Log.e(TAG, "Could not start microphone foreground service", error);
            failForegroundStart("Android couldn't start Arc's microphone listener.");
            return START_NOT_STICKY;
        }

        workerStarted = true;
        active = true;
        worker.execute(this::listenForArc);
        return START_NOT_STICKY;
    }

    private void listenForArc() {
        KeywordSpotter spotter = null;
        OnlineStream stream = null;
        AudioRecord audio = null;
        try {
            spotter = WakeWordEngine.create(getAssets());
            stream = spotter.createStream("");
            int minBufferBytes = AudioRecord.getMinBufferSize(SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
            if (minBufferBytes <= 0) throw new IllegalStateException("Audio input is unavailable.");
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                throw new SecurityException("Microphone permission was revoked.");
            }
            audio = new AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
                    Math.max(minBufferBytes, 4096));
            if (audio.getState() != AudioRecord.STATE_INITIALIZED) {
                throw new IllegalStateException("The microphone could not be initialized.");
            }
            recorder = audio;
            audio.startRecording();
            short[] pcm = new short[1024];
            while (!stopRequested) {
                int count = audio.read(pcm, 0, pcm.length, AudioRecord.READ_BLOCKING);
                if (count < 0) throw new IllegalStateException("Microphone read failed (" + count + ").");
                if (count == 0) continue;
                float[] samples = new float[count];
                for (int i = 0; i < count; i++) samples[i] = pcm[i] / 32768.0f;
                stream.acceptWaveform(samples, SAMPLE_RATE);
                while (!stopRequested && spotter.isReady(stream)) {
                    spotter.decode(stream);
                    KeywordSpotterResult result = spotter.getResult(stream);
                    if (WakeWordPhrase.matches(result.getKeyword())) {
                        stopRequested = true;
                        postWakeDetected();
                        return;
                    }
                }
            }
        } catch (Exception | LinkageError error) {
            if (!stopRequested) {
                Log.e(TAG, "Arc wake-word listener failed", error);
                mainHandler.post(() -> notifyFailure("Arc's local wake-word listener stopped. Open the app to retry."));
            }
        } finally {
            if (audio != null) {
                try {
                    if (audio.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING) audio.stop();
                } catch (IllegalStateException ignored) { }
                audio.release();
            }
            recorder = null;
            if (stream != null) stream.release();
            if (spotter != null) spotter.release();
        }
    }

    private void postWakeDetected() {
        mainHandler.post(() -> {
            if (wakeCancelled) return;
            greetingPending = true;
            speakWakeGreeting();
        });
    }

    private void speakWakeGreeting() {
        if (!greetingPending || greetingFinished) return;
        if (ttsFailed) {
            // Speech output never started, so no callback will come. Continue without the greeting.
            finishWakeGreeting(false);
            return;
        }
        if (tts == null || !ttsReady) return;
        greetingPending = false;
        tts.setOnUtteranceProgressListener(new UtteranceProgressListener() {
            @Override public void onStart(String utteranceId) { }
            @Override public void onDone(String utteranceId) {
                mainHandler.post(() -> finishWakeGreeting(true));
            }
            @Override public void onError(String utteranceId) {
                mainHandler.post(() -> finishWakeGreeting(false));
            }
        });
        if (tts.speak(WakeWordPhrase.GREETING, TextToSpeech.QUEUE_FLUSH,
                null, "arc-wake-greeting") == TextToSpeech.ERROR) {
            finishWakeGreeting(false);
        }
    }

    private void finishWakeGreeting(boolean spoken) {
        if (greetingFinished || wakeCancelled) return;
        greetingFinished = true;
        NotificationManager notifications = getSystemService(NotificationManager.class);
        if (notifications != null) {
            notifications.cancel(LISTENING_NOTIFICATION_ID);
            notifications.notify(EVENT_NOTIFICATION_ID, buildWakeNotification(spoken));
        }
        Intent detected = new Intent(ACTION_WAKE_DETECTED)
                .putExtra(MainActivity.EXTRA_WAKE_GREETING_SPOKEN, spoken)
                .setPackage(getPackageName());
        sendBroadcast(detected);
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    private void failForegroundStart(String message) {
        promoteWithoutMicrophone(message);
        notifyFailure(message);
    }

    private void promoteWithoutMicrophone(String message) {
        // Fulfill startForegroundService's contract before stopping, without requesting the microphone type.
        try {
            Notification error = buildErrorNotification(message);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                startForeground(LISTENING_NOTIFICATION_ID, error, ServiceInfo.FOREGROUND_SERVICE_TYPE_SHORT_SERVICE);
            } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(LISTENING_NOTIFICATION_ID, error, ServiceInfo.FOREGROUND_SERVICE_TYPE_NONE);
            } else {
                startForeground(LISTENING_NOTIFICATION_ID, error);
            }
        } catch (RuntimeException error) {
            Log.e(TAG, "Could not promote wake-word service without the microphone", error);
        }
    }

    private void notifyFailure(String message) {
        active = false;
        getSharedPreferences("settings", MODE_PRIVATE).edit()
                .putBoolean("wake_enabled", false).apply();
        NotificationManager notifications = getSystemService(NotificationManager.class);
        if (notifications != null && Build.VERSION.SDK_INT >= 26) {
            notifications.notify(EVENT_NOTIFICATION_ID, buildErrorNotification(message));
        }
        sendBroadcast(new Intent(ACTION_LISTENING_ERROR)
                .putExtra("message", message).setPackage(getPackageName()));
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    private void stopAudio() {
        AudioRecord current = recorder;
        if (current != null && current.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING) {
            try { current.stop(); } catch (IllegalStateException ignored) { }
        }
    }

    private void createNotificationChannels() {
        NotificationManager notifications = getSystemService(NotificationManager.class);
        if (notifications == null || Build.VERSION.SDK_INT < 26) return;
        notifications.createNotificationChannel(new NotificationChannel(LISTENING_CHANNEL,
                "Arc wake-word listening", NotificationManager.IMPORTANCE_LOW));
        notifications.createNotificationChannel(new NotificationChannel(WAKE_CHANNEL,
                "Arc wake-word alerts", NotificationManager.IMPORTANCE_DEFAULT));
    }

    private Notification buildListeningNotification() {
        PendingIntent openApp = openAppPendingIntent(false, false);
        PendingIntent stop = PendingIntent.getService(this, 1,
                new Intent(this, WakeWordService.class).setAction(ACTION_STOP),
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this, LISTENING_CHANNEL)
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle("Arc is listening")
                .setContentText("On-device wake-word detection is active.")
                .setContentIntent(openApp)
                .setOngoing(true)
                .setCategory(Notification.CATEGORY_SERVICE)
                .addAction(new Notification.Action.Builder(null, "Stop", stop).build())
                .build();
    }

    private Notification buildWakeNotification(boolean greetingSpoken) {
        return new Notification.Builder(this, WAKE_CHANNEL)
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle("Arc heard you")
                .setContentText(greetingSpoken
                        ? "Arc is ready. Tap to say your request."
                        : "Tap to greet Arc and say your request.")
                .setContentIntent(openAppPendingIntent(true, greetingSpoken))
                .setAutoCancel(true)
                .setCategory(Notification.CATEGORY_REMINDER)
                .build();
    }

    private Notification buildErrorNotification(String message) {
        return new Notification.Builder(this, WAKE_CHANNEL)
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle("Arc stopped listening")
                .setContentText(message)
                .setContentIntent(openAppPendingIntent(false, false))
                .setAutoCancel(true)
                .build();
    }

    private PendingIntent openAppPendingIntent(boolean wakeDetected, boolean greetingSpoken) {
        Intent open = new Intent(this, MainActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP
                        | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        if (wakeDetected) {
            open.putExtra(MainActivity.EXTRA_WAKE_WORD_TRIGGERED, true);
            open.putExtra(MainActivity.EXTRA_WAKE_GREETING_SPOKEN, greetingSpoken);
        }
        return PendingIntent.getActivity(this, wakeDetected ? 3 : 2, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public void onDestroy() {
        stopRequested = true;
        wakeCancelled = true;
        stopAudio();
        active = false;
        getSystemService(NotificationManager.class).cancel(LISTENING_NOTIFICATION_ID);
        worker.shutdownNow();
        if (tts != null) {
            tts.stop();
            tts.shutdown();
        }
        super.onDestroy();
    }
}
