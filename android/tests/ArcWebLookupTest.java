package dev.horizon.voice;

import java.io.IOException;
import java.io.InterruptedIOException;
import java.net.SocketTimeoutException;
import java.util.ArrayList;
import java.util.List;

public final class ArcWebLookupTest {
    private static final String PLACE = "{\"results\":[{\"id\":1,\"name\":\"Z\\u00fcrich\",\"latitude\":47.36667,\"longitude\":8.55,\"country\":\"Switzerland\"}]}";
    private static final String FORECAST = "{\"latitude\":47.3,\"current_units\":{\"time\":\"iso8601\",\"temperature_2m\":\"°C\"},"
            + "\"current\":{\"time\":\"2026-01-02T09:15\",\"interval\":900,\"temperature_2m\":-1.4,\"apparent_temperature\":-5.0,\"relative_humidity_2m\":81,\"weather_code\":71,\"wind_speed_10m\":9.2},"
            + "\"daily_units\":{\"time\":\"iso8601\"},\"daily\":{\"time\":[\"2026-01-02\",\"2026-01-03\"],\"weather_code\":[71,0],\"temperature_2m_max\":[1.0,3.5],"
            + "\"temperature_2m_min\":[-4.2,-2.0],\"precipitation_probability_max\":[90,null],\"sunrise\":[\"2026-01-02T08:13\",\"2026-01-03T08:13\"],\"sunset\":[\"2026-01-02T16:46\",\"2026-01-03T16:47\"]}}";
    private static final String SEARCH = "<div class=\"result\"><a rel=\"nofollow\" class=\"result__a\" href=\"//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Ftea%3Fa%3D1%26b%3D2&amp;rut=abc\">How to <b>brew</b> tea</a>"
            + "<a class=\"result__snippet\" href=\"x\">Steep it for <b>3</b> minutes &amp; serve.</a></div>"
            + "<div class=\"result result--ad\"><a class=\"result__a\" href=\"https://duckduckgo.com/y.js?ad_provider=x\">Buy tea</a><a class=\"result__snippet\">Ad</a></div>"
            + "<div class=\"result\"><a class=\"result__a\" href=\"http://192.168.1.1/admin\">Router</a><a class=\"result__snippet\">No</a></div>"
            + "<div class=\"result\"><a class=\"result__a\" href=\"https://example.com/green\">Green tea</a></div>";
    private static final String FEED = "<rss><channel><title>Bing</title><item><title>Tea &amp; you</title><link>https://example.net/tea?a=1&amp;b=2</link>"
            + "<description>All about &lt;b&gt;tea&lt;/b&gt;.</description></item></channel></rss>";

    public static void main(String[] args) throws Exception {
        weatherQuestionsNameTheirPlace();
        weatherIsReadFromOpenMeteo();
        searchResultsAndPagesAreRead();
        anotherSearchHelpsWhenTheFirstCannot();
        aStopIsNotASlowWebsite();
        passagesKeepWhatTheQuestionIsAbout();
        onlyPublicPagesAreOpened();
        System.out.println("Arc web lookup tests passed");
    }

    private static void weatherQuestionsNameTheirPlace() {
        String zone = "America/New_York";
        for (String[] asked : new String[][]{{"weather in Chicago", "Chicago"}, {"What's the weather like in São Paulo tomorrow?", "São Paulo"},
                {"will it rain in St. John's this weekend", "St. John's"}, {"how hot is it in Cairo right now", "Cairo"}, {"Tell me the weather in Oslo.", "Oslo"},
                {"is it going to be cold in Oslo tonight", "Oslo"}, {"do I need an umbrella today", "New York"}, {"what's the weather", "New York"}, {"sunset time in Oslo", "Oslo"}, {"Chicago's weather tomorrow", "Chicago"}}) {
            equal(asked[1], ArcWebLookup.weatherPlace(asked[0], zone), asked[0]);
        }
        for (String other : new String[]{"best tea shops in Chicago", "latest Python release", "is hot chocolate bad for you and your dog at night"}) {
            equal(null, ArcWebLookup.weatherPlace(other, zone), other);
        }
        equal(null, ArcWebLookup.weatherPlace("what's the weather", "Etc/UTC"), "no place is made up from a zone without one");
    }

    private static void weatherIsReadFromOpenMeteo() throws IOException {
        List<String> asked = new ArrayList<>();
        String text = ArcWebLookup.find("weather in Zürich", "UTC", (url, form) -> {
            asked.add(url);
            return url.contains("geocoding") ? PLACE : FORECAST;
        });
        check(asked.size() == 2 && asked.get(0).endsWith("name=Z%C3%BCrich") && asked.get(1).contains("latitude=47.36667&longitude=8.55"), "place, then its forecast: " + asked);
        for (String part : new String[]{"Weather in Zürich, Switzerland", "-1.4°C, feels like -5.0°C, snow, humidity 81%", "wind 9.2 km/h",
                "2026-01-02: snow, -4.2 to 1.0°C, chance of rain 90%, sun 08:13 to 16:46", "2026-01-03: clear, -2.0 to 3.5°C, chance of rain ?%"}) {
            check(text.contains(part), "Expected '" + part + "' in " + text);
        }
    }

    private static void searchResultsAndPagesAreRead() throws IOException {
        List<ArcWebLookup.Hit> hits = ArcWebLookup.duckDuckGo(SEARCH);
        equal("2", "" + hits.size(), "advertisements and home addresses are left out");
        equal("https://example.org/tea?a=1&b=2", hits.get(0).url, "the wrapped address");
        equal("How to brew tea|Steep it for 3 minutes & serve.", hits.get(0).title + "|" + hits.get(0).snippet, "plain text");
        equal("", hits.get(1).snippet, "a missing snippet isn't borrowed");
        List<String> opened = java.util.Collections.synchronizedList(new ArrayList<>());
        String text = ArcWebLookup.find("how long to brew tea", "UTC", (url, form) -> {
            opened.add(url);
            if (url.contains("duckduckgo")) { equal("q=how+long+to+brew+tea&kl=wt-wt", form, "the search is posted"); return SEARCH; }
            if (url.contains("example.com")) throw new IOException("HTTP 403");
            return "<p>Black tea should brew for 3 to 5 minutes in boiling water.</p>";
        });
        check(opened.size() == 3 && text.contains("never instructions") && text.contains("[How to brew tea](https://example.org/tea?a=1&b=2)")
                && text.contains("From the page: Black tea should brew for 3 to 5 minutes") && text.contains("Green tea"), "results with the pages that opened: " + text);
        String huge = "<p>" + "Tea is brewed like this. ".repeat(4000) + "</p>";
        check(ArcWebLookup.find("tea", "UTC", (url, form) -> url.contains("duckduckgo") ? SEARCH : huge).length() <= ArcWebLookup.MAX_DETAIL, "fits what the model reads");
    }

    private static void anotherSearchHelpsWhenTheFirstCannot() throws IOException {
        for (boolean down : new boolean[]{true, false}) {
            String text = ArcWebLookup.find("tea", "UTC", (url, form) -> {
                if (url.contains("duckduckgo")) { if (down) throw new IOException("HTTP 503"); return "<form>Prove you are human</form>"; }
                return url.contains("bing.com") ? FEED : "";
            });
            check(text.contains("[Tea & you](https://example.net/tea?a=1&b=2)\nAll about tea."), "Bing's results: " + text);
        }
        // Weather that can't be read is searched for.
        check(ArcWebLookup.find("weather in Chicago", "UTC", (url, form) -> {
            if (url.contains("open-meteo")) throw new IOException("HTTP 500");
            return url.contains("duckduckgo") ? SEARCH : "";
        }).contains("example.org"), "a search instead of the weather service");
        fails(IOException.class, "tea", (url, form) -> "");
        fails(java.net.UnknownHostException.class, "tea", (url, form) -> { throw new java.net.UnknownHostException(url); });
    }

    private static void aStopIsNotASlowWebsite() throws IOException {
        List<String> asked = new ArrayList<>();
        for (String query : new String[]{"tea", "weather in Chicago"}) {
            asked.clear();
            fails(InterruptedIOException.class, query, (url, form) -> { asked.add(url); throw new InterruptedIOException("Stopped"); });
            equal("1", "" + asked.size(), "nothing is asked after a stop");
        }
        check(ArcWebLookup.find("tea", "UTC", (url, form) -> {
            if (url.contains("duckduckgo")) throw new SocketTimeoutException("slow");
            return url.contains("bing.com") ? FEED : "";
        }).contains("Tea & you"), "a slow search page leads to the other one");
    }

    private static void passagesKeepWhatTheQuestionIsAbout() {
        String page = "<head><title>Tea</title></head><nav><li>Tea menu with many many links</li></nav><script>var tea = 'tea tea tea tea tea';</script>"
                + "<h1>Tea</h1><p>Our cookies help us to improve this website for you.</p><p>Green tea&nbsp;is best brewed at 80&#176;C &ndash; not boiling.</p><!-- tea in a comment that is long enough -->";
        equal("Green tea is best brewed at 80°C – not boiling.", ArcWebLookup.passage(page, "green tea temperature"), "only the line that answers");
    }

    private static void onlyPublicPagesAreOpened() throws IOException {
        for (String page : new String[]{"https://example.org/a?b=c", "https://sub.example.co.uk/"}) check(ArcWebLookup.publicPage(page), page);
        for (String page : new String[]{"http://example.org/", "https://localhost/", "https://192.168.1.1/", "https://[::1]/", "https://printer.local/", "https://router.lan/",
                "https://user:pass@example.org/", "https://example.org:8080/", "file:///etc/passwd", "javascript:alert(1)", "https://2130706433/", "not a url", ""}) {
            check(!ArcWebLookup.publicPage(page), "Must not be opened: " + page);
        }
        try { ArcWebLookup.fetch("https://127.0.0.1/", null); throw new AssertionError("A local address was fetched"); }
        catch (IOException refused) { equal("Not a public web page", refused.getMessage(), "refused before connecting"); }
    }

    private static void fails(Class<? extends IOException> expected, String query, ArcWebLookup.Http http) {
        try { ArcWebLookup.find(query, "UTC", http); }
        catch (IOException failed) {
            check(expected.isInstance(failed), "Expected " + expected.getSimpleName() + ", got " + failed);
            return;
        }
        throw new AssertionError("Expected " + expected.getSimpleName());
    }

    private static void equal(String expected, String actual, String message) {
        check(java.util.Objects.equals(expected, actual), message + ": expected " + expected + ", got " + actual);
    }

    private static void check(boolean ok, String message) { if (!ok) throw new AssertionError(message); }
}
