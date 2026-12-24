package dev.horizon.voice;

import android.content.Context;
import android.content.res.AssetFileDescriptor;
import android.content.res.AssetManager;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioTrack;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import android.speech.tts.Voice;
import android.util.Log;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.ByteBuffer;
import java.nio.channels.FileChannel;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.Random;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;

import ai.onnxruntime.OrtException;

/**
 * Arc's speaking voice. A neural model runs on this phone, so nothing is sent anywhere, and playback starts while the
 * sentence is still being made. If the model can't run, Android's offline voice reads instead.
 * Call it from the main thread; listeners are called there too.
 */
final class ArcVoice {
    interface Listener {
        /** The words now being heard. */
        default void onSentence(String text) { }
        /** Speech ended, failed or was stopped. Called once. */
        void onDone();
    }

    private static final String TAG = "ArcVoice";
    private static final String DIR = "voice/";
    private static final long IDLE_RELEASE_MS = 120_000;
    private static final int RATE = PocketVoice.RATE;
    /** Frames of 80 ms to have ready before playing, so a slow moment isn't heard. */
    private static final int HEAD_START = 3;
    /** Slower than this and each sentence is finished before it plays, because it would stutter. */
    private static final float STREAMING_PACE = .85f;
    private static final Sound END = new Sound(null, new short[0]);

    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static final ScheduledExecutorService SYNTH = Executors.newSingleThreadScheduledExecutor(task -> daemon(task, "arc-synth"));
    private static final ExecutorService PLAYER = Executors.newSingleThreadExecutor(task -> daemon(task, "arc-player"));

    // Synthesis thread only.
    private static PocketVoice engine;
    private static ScheduledFuture<?> release;
    private static float pace;  // Time taken per second of speech, last time.

    private static Speech current;  // Main thread only.
    private static volatile float level;

    private ArcVoice() { }

    private static Thread daemon(Runnable task, String name) {
        Thread thread = new Thread(task, name);
        thread.setDaemon(true);
        return thread;
    }

    /** Loudness of what is playing now, 0 to 1. */
    static float level() { return level; }

    /** Speaks text, replacing anything already playing. */
    static Speech speak(Context context, String text, Listener listener) {
        stop(current);
        Speech speech = new Speech(context.getApplicationContext(), text, listener);
        current = speech;
        SYNTH.execute(() -> synthesize(speech));
        return speech;
    }

    static void stop(Speech speech) {
        if (speech == null || speech.done) return;
        speech.cancelled = true;
        // Silence what is already buffered, so a microphone opened next doesn't hear it.
        AudioTrack track = speech.track;
        if (track != null) {
            try { track.pause(); }
            catch (IllegalStateException released) { /* It has already gone quiet. */ }
        }
        speech.finish();
    }

    /** Loads the model ahead of a reply. It is freed again after two idle minutes. */
    static void preload(Context context) {
        AssetManager assets = context.getApplicationContext().getAssets();
        SYNTH.execute(() -> {
            try { load(assets); }
            catch (IOException | OrtException | RuntimeException | LinkageError unavailable) { Log.w(TAG, "Voice model unavailable", unavailable); }
            finally { releaseWhenIdle(); }
        });
    }

    /** Records the wake greeting once, so a wake word is answered without loading the model. */
    static void prepareGreeting(Context context) {
        Context app = context.getApplicationContext();
        SYNTH.execute(() -> {
            if (greetingFile(app).exists()) return;
            try { greeting(app); }
            catch (InterruptedException interrupted) { Thread.currentThread().interrupt(); }
            catch (IOException | OrtException | RuntimeException | LinkageError unavailable) { Log.w(TAG, "Greeting not prepared", unavailable); }
            finally { releaseWhenIdle(); }
        });
    }

    static final class Speech {
        private final Context context;
        private final String text;
        private final Listener listener;
        private final BlockingQueue<Sound> queue = new ArrayBlockingQueue<>(256);
        private volatile boolean cancelled;
        private volatile AudioTrack track;  // While playing.
        private boolean done;             // Main thread only.
        private TextToSpeech systemVoice; // Main thread only.

        private Speech(Context context, String text, Listener listener) {
            this.context = context;
            this.text = text;
            this.listener = listener;
        }

        private void finish() {
            if (done) return;
            done = true;
            if (current == this) current = null;
            if (systemVoice != null) { systemVoice.stop(); systemVoice.shutdown(); }
            listener.onDone();
        }

        private void offer(Sound sound) throws InterruptedException {
            while (!cancelled && !queue.offer(sound, 100, TimeUnit.MILLISECONDS)) { /* Playback is behind. */ }
        }

        private void speakWithSystemVoice() {
            if (done) return;
            systemVoice = new TextToSpeech(context, code -> MAIN.post(() -> {
                if (done) return;
                if (code != TextToSpeech.SUCCESS || !selectOfflineVoice(systemVoice)) { finish(); return; }
                systemVoice.setAudioAttributes(attributes());
                systemVoice.setOnUtteranceProgressListener(new UtteranceProgressListener() {
                    @Override public void onStart(String id) {
                        MAIN.post(() -> { if (!done) listener.onSentence(text); });
                    }
                    @Override public void onDone(String id) { MAIN.post(Speech.this::finish); }
                    @Override public void onError(String id) { MAIN.post(Speech.this::finish); }
                });
                if (systemVoice.speak(text, TextToSpeech.QUEUE_FLUSH, null, "arc") == TextToSpeech.ERROR) finish();
            }));
        }
    }

    /** A stretch of audio. The first one of a sentence carries its words. */
    private static final class Sound {
        final String text;
        final short[] pcm;
        Sound(String text, short[] pcm) {
            this.text = text;
            this.pcm = pcm;
        }
    }

    private static void synthesize(Speech speech) {
        boolean[] started = {false};
        try {
            if (WakeWordPhrase.GREETING.equals(speech.text)) {
                play(speech, new ArrayList<>(List.of(greeting(speech.context))), started);
            } else {
                for (String part : ArcVoiceChat.sentences(speech.text)) {
                    if (speech.cancelled) return;
                    boolean stream = pace < STREAMING_PACE;
                    List<Sound> ready = new ArrayList<>();
                    render(speech.context.getAssets(), part, sound -> {
                        ready.add(sound);
                        if (stream && (started[0] || ready.size() >= HEAD_START)) play(speech, ready, started);
                        return !speech.cancelled;
                    });
                    ready.add(new Sound(null, new short[RATE / 10]));  // A breath between sentences.
                    play(speech, ready, started);
                }
            }
            if (started[0]) speech.offer(END);
            else MAIN.post(speech::finish);
        } catch (IOException | OrtException | RuntimeException | LinkageError failure) {
            Log.w(TAG, "Neural voice failed", failure);
            if (!started[0]) MAIN.post(speech::speakWithSystemVoice);
            else {
                try { speech.offer(END); }
                catch (InterruptedException interrupted) { speech.cancelled = true; }
            }
        } catch (InterruptedException interrupted) {
            speech.cancelled = true;
            Thread.currentThread().interrupt();
        } finally {
            releaseWhenIdle();
        }
    }

    /** Hands over what is ready and starts the player the first time. */
    private static void play(Speech speech, List<Sound> ready, boolean[] started) throws InterruptedException {
        if (ready.isEmpty()) return;
        if (!started[0]) {
            started[0] = true;
            PLAYER.execute(() -> play(speech));
        }
        for (Sound sound : ready) speech.offer(sound);
        ready.clear();
    }

    private static void load(AssetManager assets) throws IOException, OrtException {
        if (engine != null) return;
        long began = SystemClock.elapsedRealtime();
        engine = new PocketVoice(new PocketVoice.Files() {
            @Override public InputStream open(String name) throws IOException { return assets.open(DIR + name); }
            @Override public ByteBuffer model(String name) throws IOException {
                // Stored uncompressed in the APK, so it can be read in place instead of copied to the heap.
                try (AssetFileDescriptor file = assets.openFd(DIR + name); FileInputStream in = file.createInputStream()) {
                    return in.getChannel().map(FileChannel.MapMode.READ_ONLY, file.getStartOffset(), file.getLength());
                }
            }
        }, 2);
        Log.i(TAG, "Voice loaded in " + (SystemClock.elapsedRealtime() - began) + " ms");
    }

    private interface Sink { boolean accept(Sound sound) throws InterruptedException; }

    /** Makes one part of a reply, passing it on in 80 ms pieces without the silence before the first word. */
    private static void render(AssetManager assets, String text, Sink sink) throws IOException, OrtException, InterruptedException {
        load(assets);
        long began = SystemClock.elapsedRealtime();
        long[] firstAt = {0}, waited = {0};
        int[] samples = {0};
        ArcVoiceChat.Loudness loudness = new ArcVoiceChat.Loudness();
        engine.speak(ArcPronunciation.spoken(text), new Random(), audio -> {
            samples[0] += audio.length;
            Sound sound;
            if (firstAt[0] == 0) {
                int start = ArcVoiceChat.speechStart(audio, RATE / 50);
                if (start == audio.length) return true;
                firstAt[0] = SystemClock.elapsedRealtime();
                sound = new Sound(text, loudness.pcm(audio, start));
            } else sound = new Sound(null, loudness.pcm(audio, 0));
            long handed = SystemClock.elapsedRealtime();
            boolean more = sink.accept(sound);
            // On a long reply this waits for playback to catch up, which says nothing about the phone's speed.
            waited[0] += SystemClock.elapsedRealtime() - handed;
            return more;
        });
        if (samples[0] == 0) return;
        pace = (SystemClock.elapsedRealtime() - began - waited[0]) / (samples[0] * 1000f / RATE);
        Log.i(TAG, String.format(Locale.ROOT, "Rendered %d characters at %.2fx real time, first sound after %d ms",
                text.length(), pace, firstAt[0] - began));
    }

    private static void releaseWhenIdle() {
        if (release != null) release.cancel(false);
        release = SYNTH.schedule(() -> {
            if (engine != null) engine.close();
            engine = null;
        }, IDLE_RELEASE_MS, TimeUnit.MILLISECONDS);
    }

    private static File greetingFile(Context context) {
        return new File(context.getCacheDir(), "greeting-pocket2.pcm");
    }

    private static Sound greeting(Context context) throws IOException, OrtException, InterruptedException {
        File file = greetingFile(context);
        if (file.exists()) {
            try (DataInputStream in = new DataInputStream(new BufferedInputStream(new FileInputStream(file)))) {
                short[] pcm = new short[in.readInt()];
                for (int i = 0; i < pcm.length; i++) pcm[i] = in.readShort();
                return new Sound(WakeWordPhrase.GREETING, pcm);
            }
        }
        List<short[]> pieces = new ArrayList<>();
        int[] length = {0};
        render(context.getAssets(), WakeWordPhrase.GREETING, sound -> {
            length[0] += sound.pcm.length;
            return pieces.add(sound.pcm);
        });
        if (length[0] == 0) throw new IllegalStateException("The voice model returned no audio.");
        short[] pcm = new short[length[0]];
        int at = 0;
        for (short[] piece : pieces) {
            System.arraycopy(piece, 0, pcm, at, piece.length);
            at += piece.length;
        }
        File partial = new File(file.getPath() + ".tmp");
        try (DataOutputStream out = new DataOutputStream(new BufferedOutputStream(new FileOutputStream(partial)))) {
            out.writeInt(pcm.length);
            for (short sample : pcm) out.writeShort(sample);
        }
        if (!partial.renameTo(file)) Log.w(TAG, "Greeting could not be cached");
        return new Sound(WakeWordPhrase.GREETING, pcm);
    }

    private static AudioAttributes attributes() {
        return new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build();
    }

    private static void play(Speech speech) {
        AudioManager audio = speech.context.getSystemService(AudioManager.class);
        AudioFocusRequest focus = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
                .setAudioAttributes(attributes())
                .setOnAudioFocusChangeListener(change -> {
                    // A call or another player took over. A brief notification sound only ducks.
                    if (change == AudioManager.AUDIOFOCUS_LOSS || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) stop(speech);
                }, MAIN).build();
        AudioTrack track = null;
        try {
            if (audio.requestAudioFocus(focus) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) return;
            int buffered = 0;
            while (!speech.cancelled) {
                Sound sound = speech.queue.poll(100, TimeUnit.MILLISECONDS);
                if (sound == null) continue;
                if (sound == END) {
                    // Push the last words through the buffer before the track is released.
                    if (track != null) write(speech, track, new short[buffered]);
                    return;
                }
                if (track == null) {
                    int bytes = Math.max(RATE / 5 * 2, AudioTrack.getMinBufferSize(RATE,
                            AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT));
                    track = new AudioTrack.Builder().setAudioAttributes(attributes())
                            .setAudioFormat(new AudioFormat.Builder().setSampleRate(RATE)
                                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT).build())
                            .setBufferSizeInBytes(bytes).setTransferMode(AudioTrack.MODE_STREAM).build();
                    buffered = track.getBufferSizeInFrames();
                    speech.track = track;
                    track.play();
                }
                if (sound.text != null) MAIN.post(() -> { if (!speech.done) speech.listener.onSentence(sound.text); });
                write(speech, track, sound.pcm);
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } catch (RuntimeException failure) {
            Log.w(TAG, "Playback failed", failure);
        } finally {
            speech.cancelled = true;  // Unblocks synthesis if playback ended early.
            level = 0f;
            speech.track = null;
            if (track != null) track.release();
            audio.abandonAudioFocusRequest(focus);
            MAIN.post(speech::finish);
        }
    }

    private static void write(Speech speech, AudioTrack track, short[] pcm) {
        int block = RATE / 50;
        for (int at = 0; at < pcm.length && !speech.cancelled; ) {
            int count = Math.min(block, pcm.length - at);
            level = ArcVoiceChat.level(pcm, at, count);
            int written = track.write(pcm, at, count, AudioTrack.WRITE_BLOCKING);
            if (speech.cancelled) return;
            if (written <= 0) throw new IllegalStateException("Audio output failed (" + written + ").");
            at += written;
        }
    }

    private static boolean selectOfflineVoice(TextToSpeech tts) {
        if (tts.getVoices() == null) return false;
        Voice voice = tts.getVoice();
        if (voice != null && !voice.isNetworkConnectionRequired()) return true;
        for (Voice candidate : tts.getVoices()) {
            if (!candidate.isNetworkConnectionRequired()
                    && candidate.getLocale().getLanguage().equals(Locale.getDefault().getLanguage())
                    && tts.setVoice(candidate) == TextToSpeech.SUCCESS) return true;
        }
        return false;
    }
}
