package dev.horizon.voice;

import android.content.Context;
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

import com.k2fsa.sherpa.onnx.GeneratedAudio;
import com.k2fsa.sherpa.onnx.GenerationConfig;
import com.k2fsa.sherpa.onnx.OfflineTts;
import com.k2fsa.sherpa.onnx.OfflineTtsConfig;
import com.k2fsa.sherpa.onnx.OfflineTtsModelConfig;
import com.k2fsa.sherpa.onnx.OfflineTtsSupertonicModelConfig;

import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;

/**
 * Arc's speaking voice. A neural model runs on this phone, sentence by sentence, so nothing is sent anywhere and
 * playback starts before the whole reply is ready. If the model can't run, Android's offline voice reads instead.
 * Call it from the main thread; listeners are called there too.
 */
final class ArcVoice {
    interface Listener {
        /** The sentence now being heard. */
        default void onSentence(String text) { }
        /** Speech ended, failed or was stopped. Called once. */
        void onDone();
    }

    /** Preset speakers in the model's own order. */
    static final String[] NAMES = {"Maya", "Iris", "Vera", "Zoe", "Ruth", "Leo", "Max", "Theo", "Sam", "Cole"};

    private static final String TAG = "ArcVoice";
    private static final String PREF = "voice_speaker";
    private static final String DIR = "voice/";
    private static final long IDLE_RELEASE_MS = 120_000;
    private static final Sentence END = new Sentence("", new short[0], 0);

    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static final ScheduledExecutorService SYNTH = Executors.newSingleThreadScheduledExecutor(task -> daemon(task, "arc-synth"));
    private static final ExecutorService PLAYER = Executors.newSingleThreadExecutor(task -> daemon(task, "arc-player"));

    // Synthesis thread only.
    private static OfflineTts engine;
    private static ScheduledFuture<?> release;
    private static int steps = 8;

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

    static int speaker(Context context) {
        int saved = context.getSharedPreferences("settings", Context.MODE_PRIVATE).getInt(PREF, 0);
        return saved >= 0 && saved < NAMES.length ? saved : 0;
    }

    static void setSpeaker(Context context, int speaker) {
        context.getSharedPreferences("settings", Context.MODE_PRIVATE).edit().putInt(PREF, speaker).apply();
    }

    static Speech speak(Context context, String text, Listener listener) {
        return speak(context, text, speaker(context), listener);
    }

    /** Speaks text, replacing anything already playing. */
    static Speech speak(Context context, String text, int speaker, Listener listener) {
        stop(current);
        Speech speech = new Speech(context.getApplicationContext(), text, speaker, listener);
        current = speech;
        SYNTH.execute(() -> synthesize(speech));
        return speech;
    }

    static void stop(Speech speech) {
        if (speech == null || speech.done) return;
        speech.cancelled = true;
        speech.finish();
    }

    /** Loads the model ahead of a reply. It is freed again after two idle minutes. */
    static void preload(Context context) {
        AssetManager assets = context.getApplicationContext().getAssets();
        SYNTH.execute(() -> {
            try { load(assets); }
            catch (IOException | RuntimeException | LinkageError unavailable) { Log.w(TAG, "Voice model unavailable", unavailable); }
            finally { releaseWhenIdle(); }
        });
    }

    /** Renders the wake greeting once per speaker, so a wake word is answered without loading the model. */
    static void prepareGreeting(Context context) {
        Context app = context.getApplicationContext();
        int speaker = speaker(app);
        SYNTH.execute(() -> {
            if (greetingFile(app, speaker).exists()) return;
            try { greeting(app, speaker); }
            catch (IOException | RuntimeException | LinkageError unavailable) { Log.w(TAG, "Greeting not prepared", unavailable); }
            finally { releaseWhenIdle(); }
        });
    }

    static final class Speech {
        private final Context context;
        private final String text;
        private final int speaker;
        private final Listener listener;
        private final BlockingQueue<Sentence> queue = new ArrayBlockingQueue<>(2);
        private volatile boolean cancelled;
        private boolean done;             // Main thread only.
        private TextToSpeech systemVoice; // Main thread only.

        private Speech(Context context, String text, int speaker, Listener listener) {
            this.context = context;
            this.text = text;
            this.speaker = speaker;
            this.listener = listener;
        }

        private void finish() {
            if (done) return;
            done = true;
            if (current == this) current = null;
            if (systemVoice != null) { systemVoice.stop(); systemVoice.shutdown(); }
            listener.onDone();
        }

        private void offer(Sentence sentence) throws InterruptedException {
            while (!cancelled && !queue.offer(sentence, 100, TimeUnit.MILLISECONDS)) { /* Playback is behind. */ }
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

    private static final class Sentence {
        final String text;
        final short[] pcm;
        final int rate;
        Sentence(String text, short[] pcm, int rate) {
            this.text = text;
            this.pcm = pcm;
            this.rate = rate;
        }
    }

    private static void synthesize(Speech speech) {
        boolean started = false;
        try {
            boolean greeting = WakeWordPhrase.GREETING.equals(speech.text);
            List<String> parts = greeting ? Collections.singletonList(speech.text) : ArcVoiceChat.sentences(speech.text);
            for (String part : parts) {
                if (speech.cancelled) return;
                Sentence sentence = greeting ? greeting(speech.context, speech.speaker)
                        : render(speech.context.getAssets(), part, speech.speaker);
                if (sentence.pcm.length == 0) continue;
                if (!started) {
                    started = true;
                    PLAYER.execute(() -> play(speech));
                }
                speech.offer(sentence);
            }
            if (started) speech.offer(END);
            else MAIN.post(speech::finish);
        } catch (IOException | RuntimeException | LinkageError failure) {
            Log.w(TAG, "Neural voice failed", failure);
            if (!started) MAIN.post(speech::speakWithSystemVoice);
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

    private static void load(AssetManager assets) throws IOException {
        if (engine != null) return;
        // The native loader can abort the process on a missing file, so check that the model was packaged first.
        assets.open(DIR + "tts.json").close();
        OfflineTtsSupertonicModelConfig model = new OfflineTtsSupertonicModelConfig();
        model.setDurationPredictor(DIR + "duration_predictor.int8.onnx");
        model.setTextEncoder(DIR + "text_encoder.int8.onnx");
        model.setVectorEstimator(DIR + "vector_estimator.int8.onnx");
        model.setVocoder(DIR + "vocoder.int8.onnx");
        model.setTtsJson(DIR + "tts.json");
        model.setUnicodeIndexer(DIR + "unicode_indexer.bin");
        model.setVoiceStyle(DIR + "voice.bin");
        OfflineTtsModelConfig models = new OfflineTtsModelConfig();
        models.setSupertonic(model);
        models.setNumThreads(4);
        models.setProvider("cpu");
        OfflineTtsConfig config = new OfflineTtsConfig();
        config.setModel(models);
        long began = SystemClock.elapsedRealtime();
        engine = new OfflineTts(assets, config);
        Log.i(TAG, "Voice loaded in " + (SystemClock.elapsedRealtime() - began) + " ms");
    }

    private static Sentence render(AssetManager assets, String text, int speaker) throws IOException {
        load(assets);
        GenerationConfig config = new GenerationConfig();
        config.setSid(speaker);
        config.setNumSteps(steps);
        config.setExtra(Collections.singletonMap("lang", "en"));
        long began = SystemClock.elapsedRealtime();
        GeneratedAudio audio = engine.generateWithConfig(ArcVoiceChat.pronounce(text), config);
        int rate = audio.getSampleRate();
        float[] samples = audio.getSamples();
        if (rate <= 0 || samples.length == 0) throw new IllegalStateException("The voice model returned no audio.");
        float pace = (SystemClock.elapsedRealtime() - began) / (samples.length * 1000f / rate);
        Log.i(TAG, String.format(Locale.ROOT, "Rendered %d characters at %.2fx real time, %d steps", text.length(), pace, steps));
        // A phone too slow for full quality would pause between sentences; five steps still sound natural.
        if (pace > .7f) steps = 5;
        return new Sentence(text, ArcVoiceChat.playable(samples, rate), rate);
    }

    private static void releaseWhenIdle() {
        if (release != null) release.cancel(false);
        release = SYNTH.schedule(() -> {
            if (engine != null) engine.release();
            engine = null;
        }, IDLE_RELEASE_MS, TimeUnit.MILLISECONDS);
    }

    private static File greetingFile(Context context, int speaker) {
        return new File(context.getCacheDir(), "greeting-supertonic3-" + speaker + ".pcm");
    }

    private static Sentence greeting(Context context, int speaker) throws IOException {
        File file = greetingFile(context, speaker);
        if (file.exists()) {
            try (DataInputStream in = new DataInputStream(new BufferedInputStream(new FileInputStream(file)))) {
                int rate = in.readInt();
                short[] pcm = new short[in.readInt()];
                for (int i = 0; i < pcm.length; i++) pcm[i] = in.readShort();
                return new Sentence(WakeWordPhrase.GREETING, pcm, rate);
            }
        }
        Sentence rendered = render(context.getAssets(), WakeWordPhrase.GREETING, speaker);
        File partial = new File(file.getPath() + ".tmp");
        try (DataOutputStream out = new DataOutputStream(new BufferedOutputStream(new FileOutputStream(partial)))) {
            out.writeInt(rendered.rate);
            out.writeInt(rendered.pcm.length);
            for (short sample : rendered.pcm) out.writeShort(sample);
        }
        if (!partial.renameTo(file)) Log.w(TAG, "Greeting could not be cached");
        return rendered;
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
                Sentence sentence = speech.queue.poll(100, TimeUnit.MILLISECONDS);
                if (sentence == null) continue;
                if (sentence == END) {
                    // Push the last words through the buffer before the track is released.
                    if (track != null) write(speech, track, new short[buffered], track.getSampleRate());
                    return;
                }
                if (track == null) {
                    int bytes = Math.max(sentence.rate / 5 * 2, AudioTrack.getMinBufferSize(sentence.rate,
                            AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT));
                    track = new AudioTrack.Builder().setAudioAttributes(attributes())
                            .setAudioFormat(new AudioFormat.Builder().setSampleRate(sentence.rate)
                                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT).build())
                            .setBufferSizeInBytes(bytes).setTransferMode(AudioTrack.MODE_STREAM).build();
                    buffered = track.getBufferSizeInFrames();
                    track.play();
                }
                MAIN.post(() -> { if (!speech.done) speech.listener.onSentence(sentence.text); });
                write(speech, track, sentence.pcm, sentence.rate);
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } catch (RuntimeException failure) {
            Log.w(TAG, "Playback failed", failure);
        } finally {
            speech.cancelled = true;  // Unblocks synthesis if playback ended early.
            level = 0f;
            if (track != null) track.release();
            audio.abandonAudioFocusRequest(focus);
            MAIN.post(speech::finish);
        }
    }

    private static void write(Speech speech, AudioTrack track, short[] pcm, int rate) {
        int block = rate / 50;
        for (int at = 0; at < pcm.length && !speech.cancelled; ) {
            int count = Math.min(block, pcm.length - at);
            level = ArcVoiceChat.level(pcm, at, count);
            int written = track.write(pcm, at, count, AudioTrack.WRITE_BLOCKING);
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
