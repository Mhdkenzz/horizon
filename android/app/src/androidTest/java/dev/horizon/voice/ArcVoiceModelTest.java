package dev.horizon.voice;

import android.content.Context;
import android.test.InstrumentationTestCase;

import com.k2fsa.sherpa.onnx.KeywordSpotter;
import com.k2fsa.sherpa.onnx.OnlineStream;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;

/** Runs the speaking voice on the device, next to the wake word engine, which brings its own ONNX Runtime. */
public final class ArcVoiceModelTest extends InstrumentationTestCase {
    private static final String REPLY = "Good evening. Your meeting moved to 3:30, so there is time for a coffee first.";
    private MainActivity activity;

    @Override protected void setUp() throws Exception {
        super.setUp();
        // Android 15 gives audio focus only to an app that is on screen or running a foreground service.
        activity = launchActivity(getInstrumentation().getTargetContext().getPackageName(), MainActivity.class, null);
    }

    @Override protected void tearDown() throws Exception {
        activity.finish();
        super.tearDown();
    }

    public void testVoiceSpeaksWhileTheWakeWordEngineIsLoaded() throws Throwable {
        Context context = getInstrumentation().getTargetContext();
        KeywordSpotter spotter = WakeWordEngine.create(context.getAssets());
        OnlineStream stream = spotter.createStream("");
        try {
            assertTrue("The voice model should be heard, not Android's voice", loudest(context, REPLY) > .05f);
            // Two seconds of silence, so the wake word model runs after the voice model has.
            stream.acceptWaveform(new float[32_000], 16_000);
            int decoded = 0;
            for (; spotter.isReady(stream); decoded++) spotter.decode(stream);
            assertTrue("The wake word engine should still process audio", decoded > 0);
            assertEquals("Silence is not the wake word", "", spotter.getResult(stream).getKeyword());
        } finally {
            stream.release();
            spotter.release();
        }
    }

    public void testStoppedSpeechEndsOnceAndTheNextReplyIsHeard() throws Throwable {
        Context context = getInstrumentation().getTargetContext();
        AtomicInteger ended = new AtomicInteger();
        CountDownLatch heard = new CountDownLatch(1);
        AtomicReference<ArcVoice.Speech> speech = new AtomicReference<>();
        runTestOnUiThread(() -> speech.set(ArcVoice.speak(context, REPLY, new ArcVoice.Listener() {
            @Override public void onSentence(String text) { heard.countDown(); }
            @Override public void onDone() { ended.incrementAndGet(); }
        })));
        assertTrue("Speech should start", heard.await(120, TimeUnit.SECONDS));
        runTestOnUiThread(() -> ArcVoice.stop(speech.get()));
        assertEquals(1, ended.get());
        assertTrue("The next reply should be heard", loudest(context, "All done.") > .05f);
        getInstrumentation().waitForIdleSync();
        assertEquals("Stopped speech must not end twice", 1, ended.get());
    }

    /** Speaks text to the end. The level only moves for the neural voice, so it stays 0 if Android's voice took over. */
    private float loudest(Context context, String text) throws Throwable {
        CountDownLatch done = new CountDownLatch(1);
        AtomicReference<String> words = new AtomicReference<>();
        runTestOnUiThread(() -> ArcVoice.speak(context, text, new ArcVoice.Listener() {
            @Override public void onSentence(String sentence) { words.compareAndSet(null, sentence); }
            @Override public void onDone() { done.countDown(); }
        }));
        float loudest = 0f;
        long deadline = System.nanoTime() + TimeUnit.MINUTES.toNanos(3);
        while (!done.await(10, TimeUnit.MILLISECONDS)) {
            assertTrue("Speech should finish", System.nanoTime() < deadline);
            loudest = Math.max(loudest, ArcVoice.level());
        }
        assertNotNull("The words being heard should be reported", words.get());
        return loudest;
    }
}
