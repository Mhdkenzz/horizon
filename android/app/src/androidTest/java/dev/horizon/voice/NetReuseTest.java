package dev.horizon.voice;

import android.os.SystemClock;
import android.test.InstrumentationTestCase;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;

/** Emulator only: does disconnect() after a finished reply cost a new connection? Sends no credentials. */
public final class NetReuseTest extends InstrumentationTestCase {
    public void testReuse() throws Exception {
        // Android 15 gives an app no network unless it's in front.
        getInstrumentation().startActivitySync(new android.content.Intent(getInstrumentation().getTargetContext(), MainActivity.class)
                .addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK));
        SystemClock.sleep(3000);
        StringBuilder all = new StringBuilder();
        for (String address : new String[]{"https://slack.com/api/api.test", "https://openrouter.ai/api/v1/key"}) {
            for (boolean disconnect : new boolean[]{true, false, true, false}) {
                all.append('\n').append(address).append(disconnect ? " disconnect:" : " keep:");
                for (int i = 0; i < 6; i++) {
                    long start = SystemClock.elapsedRealtime();
                    HttpURLConnection c = (HttpURLConnection) new URL(address).openConnection();
                    int code = c.getResponseCode();
                    try (InputStream in = code >= 400 ? c.getErrorStream() : c.getInputStream()) { while (in.read(new byte[8192]) != -1) { } }
                    if (disconnect) c.disconnect();
                    all.append(' ').append(SystemClock.elapsedRealtime() - start);
                }
            }
        }
        android.util.Log.i("NetReuse", all.toString());
    }
}
