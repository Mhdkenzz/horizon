package dev.horizon.voice;

import android.content.Context;
import android.test.InstrumentationTestCase;

import com.k2fsa.sherpa.onnx.KeywordSpotter;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

public final class WakeWordModelTest extends InstrumentationTestCase {
    public void testKeywordModelContainsOnlyTheArcWakePhrase() throws Exception {
        Context context = getInstrumentation().getTargetContext();
        assertAssetExists(context, "wakeword/encoder.int8.onnx");
        assertAssetExists(context, "wakeword/decoder.int8.onnx");
        assertAssetExists(context, "wakeword/joiner.int8.onnx");
        assertAssetExists(context, "wakeword/tokens.txt");
        List<String> keywords = new ArrayList<>();
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(
                context.getAssets().open("wakeword/keywords.txt"), StandardCharsets.UTF_8))) {
            String line;
            while ((line = reader.readLine()) != null) {
                if (!line.trim().isEmpty()) keywords.add(line.trim());
            }
        }
        assertEquals("Only the requested wake phrase should be active", 1, keywords.size());
        assertEquals("Arc must be encoded as the model's BPE tokens", "▁A R C", keywords.get(0));
    }

    public void testOfflineKeywordSpotterLoadsFromAppAssets() throws Exception {
        Context context = getInstrumentation().getTargetContext();
        KeywordSpotter spotter = WakeWordEngine.create(context.getAssets());
        assertNotNull("The offline Arc spotter should initialize", spotter);
        spotter.release();
    }

    private void assertAssetExists(Context context, String path) throws Exception {
        try (java.io.InputStream input = context.getAssets().open(path)) {
            assertTrue(path + " must not be empty", input.read() >= 0);
        }
    }
}
