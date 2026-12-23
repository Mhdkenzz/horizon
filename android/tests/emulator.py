"""Checks Arc on a disposable emulator. Uses a made-up API key and blocks HTTPS, so nothing leaves the machine."""
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

PKG = "dev.horizon.voice"
OUT = "out"
APK = "android/app/build/outputs/apk"
results = []


def adb(*args, check=False, binary=False):
    r = subprocess.run(["adb", *args], capture_output=True, timeout=300)
    if check and r.returncode:
        raise RuntimeError(r.stderr.decode() + r.stdout.decode())
    return r.stdout if binary else r.stdout.decode(errors="replace")


def sh(cmd, **kw):
    return adb("shell", cmd, **kw)


def nodes():
    for _ in range(5):
        sh("uiautomator dump /sdcard/ui.xml")
        try:
            return [n.attrib for n in ET.fromstring(sh("cat /sdcard/ui.xml")).iter("node")]
        except ET.ParseError:
            time.sleep(1)
    return []


def dismiss_system_dialog():
    for n in nodes():
        if n["resource-id"].endswith("/aerr_wait"):
            tap(n)


def find(rid=None, text=None, desc=None):
    for n in nodes():
        if ((rid is None or n["resource-id"].endswith("/" + rid)) and (text is None or text in n["text"])
                and (desc is None or n["content-desc"] == desc)):
            return n
    return None


def wait(seconds=15, **kw):
    end = time.time() + seconds
    while time.time() < end:
        n = find(**kw)
        if n:
            return n
        time.sleep(0.5)
    raise AssertionError(f"not on screen: {kw}")


def tap(n):
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", n["bounds"]))
    sh(f"input tap {(x1 + x2) // 2} {(y1 + y2) // 2}")
    time.sleep(0.7)


def shot(name):
    with open(f"{OUT}/{name}.png", "wb") as f:
        f.write(adb("exec-out", "screencap", "-p", binary=True))


def launch():
    sh(f"am start -W -n {PKG}/.MainActivity")
    time.sleep(2)


def visible(text):
    return any(text in n["text"] for n in nodes())


def send(text):
    tap(wait(rid="message_input"))
    sh("input text '" + text.replace(" ", "%s") + "'")
    time.sleep(0.5)
    tap(wait(rid="send_button"))


def services():
    return sh(f"dumpsys activity services {PKG}")


class Skip(Exception):
    pass


def busy():
    return any(n["resource-id"].endswith("/thinking_indicator") or n["content-desc"] == "Cancel Arc task" for n in nodes())


def wait_idle(seconds=130):
    end = time.time() + seconds
    while "ArcTaskService" in services():
        assert time.time() < end, "the request never ended"
        time.sleep(2)


def crashes():
    log = adb("logcat", "-d", "-b", "crash") + adb("logcat", "-d", "-b", "events", "-s", "am_anr")
    return [line for line in log.splitlines() if PKG in line]


# The chat has its own run on claude/arc-chat-emulator.
VOICE = {"Automated on-device tests", "Voice chat opens and closes", "Voice saved its greeting", "Wake word on, off and fast taps"}


def case(name):
    def run(fn):
        if name not in VOICE:
            return
        try:
            dismiss_system_dialog()
            detail = fn() or ""
            assert not crashes(), "crash or ANR: " + " | ".join(crashes()[:3])
            results.append(("PASS", name, detail))
        except Skip as e:
            results.append(("SKIP", name, str(e)))
        except Exception as e:
            results.append(("FAIL", name, f"{type(e).__name__}: {e}"))
            with open(f"{OUT}/fail-{len(results)}.txt", "w") as f:
                f.write("\n".join(f'{n["resource-id"]} | {n["text"][:200]} | {n["content-desc"]}' for n in nodes()))
        shot(f"{len(results):02d}")
        adb("logcat", "-b", "crash", "-c")
        print(*results[-1], sep=" | ", flush=True)
    return run


os.makedirs(OUT, exist_ok=True)
adb("root")
adb("wait-for-device")
# The emulator's own launcher can stall on slow machines; its dialog would cover Arc.
sh("settings put global hide_error_dialogs 1")
sh("input keyevent 82")
adb("install", "-r", f"{APK}/debug/app-debug.apk", check=True)
adb("install", "-r", f"{APK}/androidTest/debug/app-debug-androidTest.apk", check=True)
sh(f"pm grant {PKG} android.permission.RECORD_AUDIO")
sh(f"pm grant {PKG} android.permission.BLUETOOTH_CONNECT")
sh(f"pm grant {PKG} android.permission.POST_NOTIFICATIONS")


def wake_button():
    if not find(rid="setup_panel"):
        tap(wait(rid="setup_toggle"))
    for _ in range(8):
        n = find(rid="wake_word_toggle")
        if n:
            return n
        sh("input swipe 500 1500 500 700 300")
    raise AssertionError("wake word button missing")


@case("Automated on-device tests")
def _():
    out = sh(f"am instrument -w -r {PKG}.test/android.test.InstrumentationTestRunner")
    with open(f"{OUT}/instrumentation.txt", "w") as f:
        f.write(out)
    ok = re.search(r"OK \((\d+) tests\)", out)
    failed = re.findall(r"Error in (\w+)", out)
    assert ok, "failed: " + ", ".join(failed) if failed else out[-400:]
    return ok.group(0)


@case("Voice chat opens and closes")
def _():
    sh(f"am force-stop {PKG}")
    launch()
    tap(wait(desc="Start voice chat"))
    wait(rid="voice_chat_end")
    time.sleep(5)
    shot("voice-chat")
    sh("input keyevent 61")
    sh("input text hidden")
    if find(rid="voice_chat_end"):
        tap(wait(rid="voice_chat_end"))
    assert "hidden" not in wait(rid="message_input")["text"], "a hardware keyboard typed into the chat behind"


@case("Voice saved its greeting")
def _():
    path = f"/data/data/{PKG}/cache/greeting-pocket1.pcm"
    for _ in range(4):
        tap(wake_button())  # Turning the wake word on prepares the greeting.
        end = time.time() + 60
        while time.time() < end and "No such" in sh(f"ls {path} 2>&1"):
            time.sleep(2)
        if "No such" not in sh(f"ls {path} 2>&1"):
            break
    adb("pull", path, f"{OUT}/greeting.pcm", check=True)
    if "WakeWordService" in services():
        tap(wake_button())
    return f"{os.path.getsize(f'{OUT}/greeting.pcm')} bytes"


@case("Reply formatting, long reply and jump to latest")
def _():
    sh(f"am force-stop {PKG}")
    launch()
    wait(text="END OF REPLY")
    for _ in range(14):
        sh("input swipe 500 700 500 1700 150")
    time.sleep(1)
    texts = "\n".join(n["text"] for n in nodes())
    assert "Sample heading" in texts, "could not scroll to the top"
    assert "##" not in texts and "**" not in texts and "```" not in texts and "](" not in texts, "raw Markdown on screen"
    shot("formatting")
    tap(wait(rid="jump_to_latest"))
    time.sleep(1.5)
    assert visible("END OF REPLY") or visible("Nothing was sent"), "did not jump to the end"


@case("Empty message cannot be sent")
def _():
    assert find(rid="send_button") is None and find(rid="mic_button"), "send is offered with no text"


@case("Request without a key explains what to do")
def _():
    send("Hello there")
    wait(text="Set an OpenRouter API key")


@case("Show Arc failures and learning")
def _():
    send("Show Arc failures")
    time.sleep(4)
    shot("failures")
    send("Show Arc learning")
    time.sleep(4)


@case("Settings save a key")
def _():
    tap(wait(rid="setup_toggle"))
    fields = [n for n in nodes() if n["class"] == "android.widget.EditText"]
    tap(fields[0])
    sh("input text emulator-fake-key")
    sh("input keyevent 111")
    for _ in range(8):
        n = find(rid="save_arc_settings")
        if n:
            break
        sh("input swipe 500 1500 500 800 300")
    tap(wait(rid="save_arc_settings"))
    time.sleep(2)
    if find(rid="save_arc_settings"):
        tap(wait(rid="setup_toggle"))
    wait(rid="message_input")


for tool in ("iptables", "ip6tables"):
    sh(f"{tool} -I OUTPUT -p tcp --dport 443 -j DROP")
    sh(f"{tool} -I OUTPUT -p udp --dport 443 -j DROP")


@case("Cancel in the app")
def _():
    send("First slow question")
    time.sleep(6)
    n = find(desc="Cancel Arc task")
    if not n:
        raise Skip("no Cancel while the model is thinking")
    start = time.time()
    tap(n)
    wait_idle(40)
    return f"stopped after {time.time() - start:.0f}s"


@case("Cancel from the notification")
def _():
    wait_idle()
    send("Second slow question")
    time.sleep(2)
    if "Cancel task" not in sh("dumpsys notification --noredact"):
        raise Skip("no Cancel in the notification while the model is thinking")
    sh("cmd statusbar expand-notifications")
    time.sleep(2)

    def action():
        return next((x for x in nodes() if x["text"].lower() == "cancel task"), None)
    n = action()
    if n is None:
        for x in nodes():
            if x["content-desc"] == "Expand" or x["resource-id"].endswith("expand_button"):
                tap(x)
                break
        n = action()
    shot("notification")
    assert n, "no cancel action in the notification"
    start = time.time()
    tap(n)
    sh("cmd statusbar collapse")
    wait_idle(40)
    return f"stopped after {time.time() - start:.0f}s"


@case("Rotate, back and leave during a request; it finishes and is saved")
def _():
    sh("cmd statusbar collapse")
    wait_idle()
    launch()
    send("Third slow question")
    time.sleep(1)
    assert busy(), "no sign that Arc is working"
    sh("settings put system accelerometer_rotation 0")
    sh("settings put system user_rotation 1")
    time.sleep(3)
    shot("landscape")
    assert busy(), "progress lost after rotation"
    sh("settings put system user_rotation 0")
    time.sleep(2)
    sh("input keyevent 4")
    sh("input keyevent 3")
    time.sleep(2)
    assert "ArcTaskService" in services(), "leaving Arc stopped the request"
    wait_idle()
    launch()
    wait(text="Third slow question")
    texts = [n["text"] for n in nodes() if n["text"]]
    assert not busy(), "still shows progress after the request ended"
    return "last texts: " + " / ".join(texts[-3:])[:240]


@case("Wake word on, off and fast taps")
def _():
    wait_idle()
    tap(wake_button())
    time.sleep(4)
    assert "WakeWordService" in services() and "isForeground=true" in services(), "service did not start in the foreground"
    tap(wake_button())
    time.sleep(3)
    assert "WakeWordService" not in services(), "service did not stop"
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", wake_button()["bounds"]))
    for _ in range(7):
        sh(f"input tap {(x1 + x2) // 2} {(y1 + y2) // 2}")
    time.sleep(5)
    running, label = "WakeWordService" in services(), wake_button()["text"]
    if not running:
        tap(wake_button())
        time.sleep(3)
    return f"after 7 taps running={running}, button={label!r}"


@case("Microphone permission removed while wake word is on")
def _():
    sh(f"pm revoke {PKG} android.permission.RECORD_AUDIO")
    time.sleep(2)
    for _ in range(2):
        launch()
        sh("input keyevent 3")
        time.sleep(2)
    launch()
    assert "WakeWordService" not in services(), "service is running without the permission"


@case("Large text and dark mode")
def _():
    sh("settings put system font_scale 1.5")
    sh("cmd uimode night yes")
    time.sleep(2)
    launch()
    if find(rid="setup_panel"):
        tap(wait(rid="setup_toggle"))
    wait(rid="message_input")


with open(f"{OUT}/logcat.txt", "w") as f:
    f.write("\n".join(line for line in adb("logcat", "-d").splitlines()
                      if re.search(r"AndroidRuntime|TestRunner|WakeWord|ArcVoice|ArcTask|dev\.horizon", line)))
with open(f"{OUT}/report.md", "w") as f:
    f.write("\n".join(f"- {s}: {n}. {d}" for s, n, d in results) + "\n")
sys.exit(any(s == "FAIL" for s, _, _ in results))
