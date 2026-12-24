package dev.horizon.voice;

import java.io.IOException;
import java.util.List;

public final class DesktopResultLabelTest {
    public static void main(String[] args) throws IOException {
        for (String label : List.of("Intel(R) Core(TM) i7-1165G7 @ 2.80GHz", "NVIDIA RTX 3060 / Intel UHD",
                "TigerLake-LP GT2 [Iris Xe Graphics]", "Notepad++", "Arc's Music & Video, User’s Edition®™", "A".repeat(80))) {
            if (!label.equals(DesktopResultLabel.checked("app", label))) throw new AssertionError("Changed label: " + label);
        }
        for (String label : List.of("A".repeat(81), "", "App\nName", "App\n", "\tApp", "App\u0000", "A\u0085B",
                "GPU <unknown>", "App [site](https://example.com)", "App [site](/guide)", "App [site][guide]")) {
            rejects("app", label);
        }
        String dualGpu = "NVIDIA GeForce RTX 4070 Laptop GPU / Intel® Iris® Xe Graphics [Tiger Lake-LP GT2 Integrated Graphics]";
        for (String key : List.of("cpu", "gpu")) {
            for (String label : List.of(dualGpu, "Intel UHD Graphics 630; NVIDIA GeForce GTX 1650 Mobile / Max-Q", "A".repeat(160))) {
                if (!label.equals(DesktopResultLabel.checked(key, label))) throw new AssertionError("Changed " + key + ": " + label);
            }
            rejects(key, "A".repeat(161));
        }
        rejects("app", dualGpu);
        rejects("app", "Calculator; Clock");
        rejects("actual_display", "A".repeat(81));
        System.out.println("Desktop result label tests passed");
    }

    private static void rejects(String key, String label) {
        try {
            DesktopResultLabel.checked(key, label);
            throw new AssertionError("Accepted invalid " + key + ": " + label);
        } catch (IOException expected) { }
    }
}
