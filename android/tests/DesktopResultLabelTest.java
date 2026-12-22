package dev.horizon.voice;

import java.io.IOException;
import java.util.List;

public final class DesktopResultLabelTest {
    public static void main(String[] args) throws IOException {
        for (String label : List.of("Intel(R) Core(TM) i7-1165G7 @ 2.80GHz", "NVIDIA RTX 3060 / Intel UHD",
                "TigerLake-LP GT2 [Iris Xe Graphics]", "Notepad++", "A".repeat(80))) {
            if (!label.equals(DesktopResultLabel.checked(label))) throw new AssertionError("Changed label: " + label);
        }
        for (String label : List.of("A".repeat(81), "", "App\nName", "App\n", "\tApp", "App\u0000", "A\u0085B",
                "GPU <unknown>", "App [site](https://example.com)", "App [site](/guide)", "App [site][guide]")) {
            try {
                DesktopResultLabel.checked(label);
                throw new AssertionError("Accepted invalid label: " + label);
            } catch (IOException expected) { }
        }
        System.out.println("Desktop result label tests passed");
    }
}
