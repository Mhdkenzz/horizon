package dev.horizon.voice;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.FloatBuffer;
import java.nio.LongBuffer;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Random;

import ai.onnxruntime.NodeInfo;
import ai.onnxruntime.OnnxTensor;
import ai.onnxruntime.OnnxValue;
import ai.onnxruntime.OrtEnvironment;
import ai.onnxruntime.OrtException;
import ai.onnxruntime.OrtSession;
import ai.onnxruntime.TensorInfo;

/**
 * Kyutai's Pocket TTS on ONNX Runtime. A small language model writes speech 80 ms at a time and each piece is decoded
 * at once, so it can be heard while the rest of the sentence is still being written. No Android classes, so it also
 * runs in host tests. Use one instance from one thread.
 */
final class PocketVoice implements AutoCloseable {
    interface Files {
        InputStream open(String name) throws IOException;
        /** The model's bytes in a direct buffer. */
        ByteBuffer model(String name) throws IOException;
    }
    interface Sink { /** Takes 80 ms of audio. Returns false to stop. */ boolean accept(float[] audio) throws InterruptedException; }

    static final int RATE = 24_000;
    private static final int LATENT = 32;
    private static final int TEXT_WIDTH = 1024;
    private static final float FRAMES_PER_SECOND = 12.5f;
    /** Square root of the sampling temperature. */
    private static final float NOISE = (float) Math.sqrt(.5);
    private static final float END_THRESHOLD = -4f;
    private static final int MIN_FRAMES = 6;
    private static final int DECODER_CONTEXT = 250;

    private final OrtEnvironment environment = OrtEnvironment.getEnvironment();
    private final List<OrtSession> sessions = new ArrayList<>();
    private final OrtSession text;
    private final OrtSession speech;
    private final OrtSession flow;
    private final OrtSession decoder;
    private final Tokens tokens;
    private final Files files;
    private final ByteBuffer voice;

    PocketVoice(Files files, int threads) throws IOException, OrtException {
        this.files = files;
        try {
            tokens = new Tokens(files.open("vocabulary.txt"));
            text = session("text.onnx", 1);
            speech = session("speech.onnx", threads);
            flow = session("flow.onnx", 1);
            decoder = session("decoder.onnx", threads);
            voice = ByteBuffer.wrap(read(files.open("voice.bin"))).order(ByteOrder.LITTLE_ENDIAN);
        } catch (IOException | OrtException | RuntimeException failure) {
            close();
            throw failure;
        }
    }

    private OrtSession session(String name, int threads) throws IOException, OrtException {
        try (OrtSession.SessionOptions options = new OrtSession.SessionOptions()) {
            options.setIntraOpNumThreads(threads);
            // Threads sleep between steps instead of busy-waiting. The audio is the same for much less processor time.
            options.addConfigEntry("session.intra_op.allow_spinning", "0");
            OrtSession session = environment.createSession(files.model(name), options);
            sessions.add(session);
            return session;
        }
    }

    /** Speaks text of at most about 50 tokens. */
    void speak(String words, Random random, Sink sink) throws OrtException, InterruptedException {
        long[] ids = tokens.encode(words);
        if (ids.length == 0) return;
        int frames = (int) Math.ceil((ids.length / 3f + 2) * FRAMES_PER_SECOND);
        // Very short text needs a little more room for its last sound.
        int afterEnd = words.trim().split("\\s+").length <= 4 ? 5 : 3;
        try (Memory said = new Memory(speech, voice.getInt(0) + ids.length + frames, Integer.MAX_VALUE);
             Memory heard = new Memory(decoder, 4 * DECODER_CONTEXT, DECODER_CONTEXT);
             OnnxTensor noText = tensor(new float[0], 1, 0, TEXT_WIDTH);
             OnnxTensor zero = tensor(new float[1], 1, 1);
             OnnxTensor one = tensor(new float[] {1f}, 1, 1)) {
            said.start(voice);
            try (OnnxTensor id = OnnxTensor.createTensor(environment, LongBuffer.wrap(ids), new long[] {1, ids.length});
                 OrtSession.Result embedded = text.run(Collections.singletonMap("token_ids", id));
                 OnnxTensor noSound = tensor(new float[0], 1, 0, LATENT)) {
                said.run(Map.of("sequence", noSound, "text_embeddings", (OnnxTensor) embedded.get(0)));
            }
            float[] latent = new float[LATENT];
            Arrays.fill(latent, Float.NaN);  // The model's own mark for "nothing said yet".
            int end = Integer.MAX_VALUE;
            for (int frame = 0; frame < frames; frame++) {
                float[] condition;
                try (OnnxTensor previous = tensor(latent, 1, 1, LATENT)) {
                    OrtSession.Result step = said.run(Map.of("sequence", previous, "text_embeddings", noText));
                    condition = floats(step.get("conditioning").get());
                    if (end == Integer.MAX_VALUE && frame >= MIN_FRAMES && floats(step.get("eos_logit").get())[0] > END_THRESHOLD) end = frame;
                }
                if (end != Integer.MAX_VALUE && frame >= end + afterEnd) return;
                float[] noise = new float[LATENT];
                for (int i = 0; i < LATENT; i++) noise[i] = (float) random.nextGaussian() * NOISE;
                try (OnnxTensor c = tensor(condition, 1, condition.length);
                     OnnxTensor x = tensor(noise, 1, LATENT);
                     OrtSession.Result direction = flow.run(Map.of("c", c, "s", zero, "t", one, "x", x))) {
                    latent = floats(direction.get(0));
                }
                for (int i = 0; i < LATENT; i++) latent[i] += noise[i];
                try (OnnxTensor next = tensor(latent, 1, 1, LATENT)) {
                    if (!sink.accept(floats(heard.run(Map.of("latent", next)).get(0)))) return;
                }
            }
        }
    }

    private OnnxTensor tensor(float[] values, long... shape) throws OrtException {
        return OnnxTensor.createTensor(environment, FloatBuffer.wrap(values), shape);
    }

    private static float[] floats(OnnxValue value) {
        FloatBuffer buffer = ((OnnxTensor) value).getFloatBuffer();
        float[] values = new float[buffer.remaining()];
        buffer.get(values);
        return values;
    }

    /**
     * What a streaming model remembers between steps: attention keys and values, one row per step, and any small
     * states. The rows stay in place here and the model returns only new ones, so a step costs the same throughout.
     */
    private final class Memory implements AutoCloseable {
        private final OrtSession session;
        private final List<FloatBuffer> rows = new ArrayList<>();
        private final Map<String, OnnxTensor> states = new HashMap<>();
        private final int capacity;
        private final int context;
        private long[] shape;     // 1, rows, heads, width
        private int width;
        private int from;
        private int to;
        private long steps;
        private OrtSession.Result last;

        Memory(OrtSession session, int capacity, int context) throws OrtException {
            this.session = session;
            this.capacity = capacity;
            this.context = context;
            try {
                for (NodeInfo node : session.getInputInfo().values()) {
                    long[] sides = ((TensorInfo) node.getInfo()).getShape();
                    if (node.getName().startsWith("state_")) {
                        int size = 1;
                        for (long side : sides) size *= (int) side;
                        states.put(node.getName(), tensor(new float[size], sides));
                    } else if (node.getName().matches("[kv]\\d+")) {
                        shape = sides;
                        width = (int) (sides[2] * sides[3]);
                        rows.add(direct(capacity * width));
                    }
                }
            } catch (OrtException | RuntimeException failure) {
                close();
                throw failure;
            }
        }

        /** Starts from a recorded voice: a row count, then the rows of k0, v0, k1, v1 and so on. */
        void start(ByteBuffer voice) {
            ByteBuffer recorded = voice.duplicate().order(ByteOrder.LITTLE_ENDIAN);
            recorded.position(4);
            add(recorded.asFloatBuffer(), voice.getInt(0));
        }

        private void add(FloatBuffer fresh, int count) {
            if (to + count > capacity) {
                for (FloatBuffer row : rows) window(row, 0, to - from).put(window(row, from, to));
                to -= from;
                from = 0;
            }
            for (int i = 0; i < rows.size(); i++) window(rows.get(i), to, to + count).put(window(fresh, i * count, (i + 1) * count));
            to += count;
            steps += count;
            from = Math.max(from, to - context);
        }

        private FloatBuffer window(FloatBuffer row, int start, int end) {
            FloatBuffer part = row.duplicate();
            part.limit(end * width).position(start * width);
            return part.slice();
        }

        /** The result stays valid until the next step. */
        OrtSession.Result run(Map<String, OnnxTensor> extra) throws OrtException {
            Map<String, OnnxTensor> inputs = new HashMap<>(states);
            inputs.putAll(extra);
            List<OnnxTensor> passing = new ArrayList<>();
            OrtSession.Result result;
            try {
                shape[1] = to - from;
                for (int i = 0; i < rows.size(); i++) {
                    OnnxTensor past = OnnxTensor.createTensor(environment, window(rows.get(i), from, to), shape);
                    passing.add(past);
                    inputs.put((i % 2 == 0 ? "k" : "v") + i / 2, past);
                }
                OnnxTensor offset = OnnxTensor.createTensor(environment, LongBuffer.wrap(new long[] {steps}), new long[] {1});
                passing.add(offset);
                inputs.put("offset", offset);
                result = session.run(inputs);
            } finally {
                for (OnnxTensor used : passing) used.close();
            }
            closeStates();
            last = result;
            for (Map.Entry<String, OnnxValue> output : result) {
                if (output.getKey().startsWith("out_state_")) states.put(output.getKey().substring(4), (OnnxTensor) output.getValue());
            }
            OnnxTensor fresh = (OnnxTensor) result.get("rows").get();
            add(fresh.getFloatBuffer(), (int) fresh.getInfo().getShape()[1]);
            return result;
        }

        private void closeStates() {
            if (last != null) last.close();  // Owns every state after the first step.
            else for (OnnxTensor state : states.values()) state.close();
            last = null;
            states.clear();
        }

        @Override public void close() { closeStates(); }
    }

    private static FloatBuffer direct(int size) {
        return ByteBuffer.allocateDirect(size * 4).order(ByteOrder.nativeOrder()).asFloatBuffer();
    }

    /** The model's vocabulary: words are cut into the most likely run of pieces. */
    static final class Tokens {
        private static final int FIRST_BYTE = 4;
        private final Map<String, Integer> ids = new HashMap<>();
        private final List<Float> scores = new ArrayList<>();
        private int longest;
        private float unknown;

        Tokens(InputStream vocabulary) throws IOException {
            try (BufferedReader lines = new BufferedReader(new InputStreamReader(vocabulary, StandardCharsets.UTF_8))) {
                for (String line; (line = lines.readLine()) != null; ) {
                    int tab = line.indexOf('\t');
                    String piece = line.substring(tab + 1);
                    if (scores.size() >= FIRST_BYTE + 256) ids.put(piece, scores.size());
                    scores.add(Float.parseFloat(line.substring(0, tab)));
                    longest = Math.max(longest, piece.length());
                    unknown = Math.min(unknown, scores.get(scores.size() - 1) - 10);
                }
            }
        }

        long[] encode(String text) {
            text = text.trim().replaceAll("\\s+", " ");
            if (text.isEmpty()) return new long[0];
            text = "▁" + text.replace(' ', '▁');
            int length = text.length();
            float[] best = new float[length + 1];
            int[] from = new int[length + 1], token = new int[length + 1];
            Arrays.fill(best, Float.NEGATIVE_INFINITY);
            best[0] = 0;
            for (int start = 0; start < length; start++) {
                if (best[start] == Float.NEGATIVE_INFINITY) continue;
                int character = Character.charCount(text.codePointAt(start));
                boolean single = false;
                for (int end = start + 1; end <= Math.min(length, start + longest); end++) {
                    Integer id = ids.get(text.substring(start, end));
                    if (id == null) continue;
                    single |= end == start + character;
                    if (best[start] + scores.get(id) > best[end]) {
                        best[end] = best[start] + scores.get(id);
                        from[end] = start;
                        token[end] = id;
                    }
                }
                int end = start + character;
                if (!single && best[start] + unknown > best[end]) {
                    best[end] = best[start] + unknown;
                    from[end] = start;
                    token[end] = -1;
                }
            }
            List<Long> found = new ArrayList<>();
            for (int end = length; end > 0; end = from[end]) {
                if (token[end] >= 0) { found.add((long) token[end]); continue; }
                byte[] bytes = text.substring(from[end], end).getBytes(StandardCharsets.UTF_8);
                for (int i = bytes.length - 1; i >= 0; i--) found.add((long) FIRST_BYTE + (bytes[i] & 0xff));
            }
            long[] encoded = new long[found.size()];
            for (int i = 0; i < encoded.length; i++) encoded[i] = found.get(encoded.length - 1 - i);
            return encoded;
        }
    }

    private static byte[] read(InputStream in) throws IOException {
        try (InputStream input = in; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] block = new byte[1 << 16];
            for (int count; (count = input.read(block)) > 0; ) out.write(block, 0, count);
            return out.toByteArray();
        }
    }

    @Override public void close() {
        for (OrtSession session : sessions) {
            try { session.close(); } catch (OrtException ignored) { /* Already closed. */ }
        }
        sessions.clear();
    }
}
