package dev.horizon.voice;

import android.content.res.AssetManager;

import com.k2fsa.sherpa.onnx.FeatureConfig;
import com.k2fsa.sherpa.onnx.KeywordSpotter;
import com.k2fsa.sherpa.onnx.KeywordSpotterConfig;
import com.k2fsa.sherpa.onnx.OnlineModelConfig;
import com.k2fsa.sherpa.onnx.OnlineTransducerModelConfig;

final class WakeWordEngine {
    private WakeWordEngine() { }

    static KeywordSpotter create(AssetManager assets) {
        FeatureConfig features = new FeatureConfig(16000, 80, 0.0f);
        OnlineTransducerModelConfig transducer = new OnlineTransducerModelConfig();
        transducer.setEncoder("wakeword/encoder.int8.onnx");
        transducer.setDecoder("wakeword/decoder.int8.onnx");
        transducer.setJoiner("wakeword/joiner.int8.onnx");

        OnlineModelConfig model = new OnlineModelConfig();
        model.setTransducer(transducer);
        model.setTokens("wakeword/tokens.txt");
        // A second thread would busy-wait between steps, using far more power than the model itself.
        model.setNumThreads(1);
        model.setProvider("cpu");
        model.setModelType("zipformer2");
        model.setModelingUnit("bpe");

        KeywordSpotterConfig config = new KeywordSpotterConfig();
        config.setFeatConfig(features);
        config.setModelConfig(model);
        config.setKeywordsFile("wakeword/keywords.txt");
        config.setKeywordsScore(1.0f);
        config.setKeywordsThreshold(0.45f);
        return new KeywordSpotter(assets, config);
    }
}
