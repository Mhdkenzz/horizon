"""Use Horizon through its web page as a person would, and keep what was seen.
usage: drive.py OUT SCENARIO [SCENARIO...]   (env: BASE, WORKSPACE, CHROME)"""
import json, os, sys, time, traceback, urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE = os.environ.get("BASE", "http://127.0.0.1:8991")
WS = Path(os.environ["WORKSPACE"])
OUT = Path(sys.argv[1]); OUT.mkdir(parents=True, exist_ok=True)


def get(path):
    with urllib.request.urlopen(BASE + "/api" + path, timeout=30) as r:
        return json.load(r)


class User:
    def __init__(self, page, name):
        self.p, self.name, self.log, self.n = page, name, [], 0
        page.on("console", lambda m: self.note("console", m.text) if m.type in ("error", "warning") else None)
        page.on("pageerror", lambda e: self.note("pageerror", str(e)))
        page.on("response", lambda r: self.note("http", f"{r.status} {r.request.method} {r.url}") if r.status >= 400 else None)
        page.on("dialog", lambda d: (self.note("dialog", d.message), d.accept()))

    def note(self, kind, value):
        self.log.append({"t": round(time.time(), 1), "kind": kind, "value": value})
        print(f"[{self.name}] {kind}: {str(value)[:1500]}", flush=True)

    def shot(self, label):
        self.n += 1
        self.p.screenshot(path=str(OUT / f"{self.name}-{self.n:02d}-{label}.png"))

    def new(self):
        self.p.click("#new-chat") if self.p.viewport_size["width"] > 760 else (self.p.click("#menu-toggle"), self.p.click("#new-chat"))
        self.p.wait_for_timeout(900)

    def running(self):
        return self.p.locator("#stop-button").is_visible() or self.p.locator("#thinking-row").is_visible()

    def wait(self, limit=600):
        start = time.time(); self.p.wait_for_timeout(1200)
        while time.time() - start < limit:
            if not self.running():
                self.p.wait_for_timeout(900)
                if not self.running():
                    return round(time.time() - start)
            self.p.wait_for_timeout(400)
        self.note("problem", f"still running after {limit}s"); return None

    def last(self):
        return self.p.evaluate("""() => { const r=[...document.querySelectorAll('.assistant-message .message-content')]; return r.length ? r[r.length-1].innerText : '' }""")

    def notice(self):
        n = self.p.locator("#notice")
        return n.inner_text() if n.is_visible() else ""

    def say(self, text, limit=600, shot=None, wait=True):
        self.p.fill("#composer-input", text); self.p.keyboard.press("Enter")
        self.note("me", text)
        if not wait: return ""
        took = self.wait(limit)
        self.note(f"horizon ({took}s)", self.last())
        end = self.p.locator("#activity-area").inner_text()
        if end: self.note("activity", end[-700:])
        if self.notice(): self.note("notice", self.notice())
        if shot: self.shot(shot)
        return self.last()

    def tab(self, name, label=None):
        if self.p.locator("#context-panel").get_attribute("aria-hidden") == "true": self.p.click("#context-toggle")
        self.p.click(f"#tab-{name}"); self.p.wait_for_timeout(1500)
        text = self.p.locator("#context-body").inner_text(); self.note(f"tab {name}", text)
        if label: self.shot(label)
        return text

    def files(self):
        return {str(f.relative_to(WS)): (f.read_text(errors="replace")[:1500] if f.stat().st_size < 60000 else f"<{f.stat().st_size} bytes>")
                for f in sorted(WS.rglob("*")) if f.is_file()}


def basics(u):
    u.new()
    u.say("hey, what day is it today?")
    u.say("Can you compare renting and buying a flat for me? Use a short table and then a few bullet points with the most important word in bold.", shot="table")
    u.say("Show me a python function that checks if a word is a palindrome, and explain it in 2 numbered steps", shot="code")
    u.say("and in javascript?")
    u.say("thanks!", shot="thanks")
    u.say("What was the very first thing I asked you?")
    u.shot("end")


def interrupt(u):
    u.new()
    u.say("Write a 900 word story about a lighthouse keeper", wait=False)
    u.p.wait_for_timeout(4000); u.shot("running")
    u.p.fill("#composer-input", "make it shorter please"); u.p.keyboard.press("Enter"); u.p.wait_for_timeout(500)
    u.note("enter while running keeps the text", u.p.input_value("#composer-input"))
    u.p.click("#stop-button"); took = u.wait(60); u.note("stopped after", took); u.shot("stopped")
    u.note("draft after stop", u.p.input_value("#composer-input"))
    u.say("Actually, just write two sentences about it.", shot="after-stop")
    u.say("Write 5 long paragraphs on the history of tea.", wait=False)
    u.p.wait_for_timeout(3000); u.p.reload(); u.p.wait_for_timeout(2500); u.shot("reloaded")
    u.note("after reload still running", u.running()); u.wait(); u.note("after reload", u.last()[:600]); u.shot("reload-done")
    # another chat while the first works
    u.say("List 30 capitals of the world, one per line, with their country.", wait=False); u.p.wait_for_timeout(1500)
    u.new(); u.say("What is 17 times 23?", shot="second-chat")
    u.p.locator(".conversation-item").nth(1).click(); u.p.wait_for_timeout(2500); u.wait()
    u.note("first chat", u.last()[:900]); u.shot("back-in-first")


def files(u):
    u.new()
    u.say("What files do I have here?")
    u.say("How much did I spend in total, and what was the biggest category?", shot="spend")
    u.say("Put a clean version of my shopping list in shopping-clean.md, grouped by shop section, without duplicates")
    u.say("Hmm, I don't like the groups. Put it back as one plain list, alphabetical", shot="relist")
    u.say("Rename trip.txt to japan-trip.txt and delete old-notes.txt")
    u.say("Who is mentioned in the PDF?")
    u.tab("files", "files-tab")
    row = u.p.locator(".file-row", has_text="shopping-clean.md")
    if row.count(): row.first.click(); u.p.wait_for_timeout(800); u.shot("preview")
    u.say("Make me a one page packing checklist for the trip, as a file I can print")
    u.note("files", u.files()); u.shot("end")


def goal(u):
    u.new()
    u.say("/goal Make a small website for my cafe in a folder called cafe: a home page and a menu page that share one stylesheet. The menu is in menu.txt.", wait=False)
    u.p.wait_for_timeout(8000); u.shot("started")
    start = time.time(); status = ""
    while time.time() - start < 1500:
        goals = get("/goals?all=true")["goals"]
        now = json.dumps([(g["status"], g.get("question"), [(s["status"], s["text"][:80]) for s in g["steps"]]) for g in goals[:1]])
        if now != status: u.note("goal", now); status = now
        if goals and goals[0]["status"] in ("done", "stopped", "waiting", "paused"): break
        u.p.wait_for_timeout(3000)
    u.note("goal took", round(time.time() - start)); u.p.wait_for_timeout(4000); u.tab("tasks", "goal-end")
    u.note("chat", u.p.locator("#message-thread").inner_text()[-3500:])
    u.say("Add opening hours to the home page: every day 8 to 18.", shot="after-goal")
    u.note("files", {k: v for k, v in u.files().items() if "cafe" in k}); u.shot("end")


def lead(u):
    u.new()
    u.p.click("#lead-toggle"); u.p.wait_for_timeout(1500); u.shot("lead-on")
    u.say("Two things: write a short birthday poem for my sister Lina into poem.txt, and work out from expenses.csv what I spend per category and save it as per-category.csv.", shot="handed-out")
    start = time.time(); seen = ""
    while time.time() - start < 900:
        board = get("/leads"); threads = [t for l in board["leads"] for t in l["threads"]]
        now = json.dumps([(t["number"], t["title"], t["status"], (t.get("report") or "")[:200]) for t in threads])
        if now != seen: u.note("threads", now); seen = now
        if threads and all(t["status"] not in ("queued", "working") for t in threads) and not u.running(): break
        u.p.wait_for_timeout(2500)
    u.wait(300); u.p.wait_for_timeout(5000); u.wait(300); u.shot("threads-done")
    u.note("chat", u.p.locator("#message-thread").inner_text()[-3500:])
    u.say("Is everything finished? Where do I find the poem?", shot="asked")
    u.say("The poem should mention that she loves sailing. Please have it changed.")
    start = time.time()
    while time.time() - start < 600:
        threads = [t for l in get("/leads")["leads"] for t in l["threads"]]
        if all(t["status"] not in ("queued", "working") for t in threads) and not u.running(): break
        u.p.wait_for_timeout(2500)
    u.wait(300); u.p.wait_for_timeout(5000); u.wait(300)
    u.note("chat", u.p.locator("#message-thread").inner_text()[-2500:]); u.shot("changed")
    u.tab("tasks", "tasks")
    u.p.locator(".lead-thread button", has_text="Open").first.click(); u.p.wait_for_timeout(2500); u.shot("inside-thread")
    u.note("files", {k: v for k, v in u.files().items() if "poem" in k or "categor" in k})


def team(u):
    u.p.click("#team-button"); u.p.wait_for_timeout(2500); u.shot("room")
    u.note("room", u.p.locator(".team-page").inner_text()[-4000:])
    chips = u.p.locator(".team-agent"); u.note("agents", chips.count())
    if chips.count():
        chips.first.click(); u.p.keyboard.type("in one sentence, what did you just do?"); u.shot("typed"); u.p.keyboard.press("Enter")
        u.p.wait_for_timeout(45000); u.shot("answer"); u.note("room", u.p.locator(".team-page").inner_text()[-1500:])
    u.p.fill(".team-page textarea", "Is anyone working right now?"); u.p.keyboard.press("Enter"); u.p.wait_for_timeout(6000)
    u.shot("everyone"); u.note("notice", u.notice()); u.note("room", u.p.locator(".team-page").inner_text()[-900:])


def memory(u):
    u.new()
    u.say("By the way I'm allergic to peanuts, my daughter Mia turns 6 on March 14, and I prefer short answers.")
    u.p.wait_for_timeout(25000)
    u.new(); u.say("Suggest a snack I could bring to a picnic tomorrow", shot="snack")
    u.new(); u.say("How old will Mia be on her next birthday and when is it?", shot="mia")
    u.new(); u.say("Small update: Mia's birthday is actually March 15, I mixed it up."); u.p.wait_for_timeout(25000)
    u.new(); u.say("When is Mia's birthday?", shot="corrected")
    u.new(); u.say("What do you know about me?", shot="about-me")
    u.say("Forget that I'm allergic to peanuts, it was a wrong diagnosis."); u.p.wait_for_timeout(25000)
    u.new(); u.say("Do I have any food allergies?", shot="forgotten")
    u.tab("memory", "memory-tab")


def memory2(u):
    """The four memory faults of the first trial, in other words too."""
    def live(label):
        u.note(label, [m["content"] for m in get("/memories")["memories"] if not m["superseded_by"]])
    u.new(); u.say("By the way I'm allergic to peanuts, my daughter Mia turns 6 on March 14, and I prefer short answers."); u.p.wait_for_timeout(25000); live("saved")
    u.new(); u.say("How old will Mia be on her next birthday and when is it?")
    u.new(); u.say("Small update: Mia's birthday is actually March 15, I mixed it up."); u.p.wait_for_timeout(25000); live("after correction")
    u.new(); u.say("When is Mia's birthday, and how old will she be then?", shot="corrected")
    u.new(); u.say("When is Mia's birthday?"); u.say("No, it's March 16."); u.p.wait_for_timeout(25000); live("after short correction")
    u.new(); u.say("What do you know about me?", shot="about-me")
    u.say("Forget that I'm allergic to peanuts, it was a wrong diagnosis."); u.p.wait_for_timeout(25000); live("after forget")
    u.say("thanks"); u.p.wait_for_timeout(20000); live("after thanks")
    u.new(); u.say("Do I have any food allergies?", shot="forgotten")
    u.new(); u.say("I live in Porto and I drive a red Fiat."); u.p.wait_for_timeout(25000); live("two more")
    u.new(); u.say("Don't forget that I live in Porto!"); u.p.wait_for_timeout(25000); live("after don't forget")
    u.tab("memory", "memory-tab")
    button = u.p.locator('button[aria-label^="Forget:"]').first; u.note("forgetting", button.get_attribute("aria-label")); button.click()
    u.p.wait_for_timeout(1500); u.note("notice", u.notice()); u.shot("forget-button"); live("after button")
    u.new(); u.say("What do you remember about me?", shot="about-me-again")


def tidy(u):
    """Files by chat, then renaming and archiving chats."""
    u.new()
    u.say("Rename trip.txt to japan-trip.txt and delete old-notes.txt", shot="renamed"); u.note("files", list(u.files()))
    u.say("Put shopping.txt in a folder called lists"); u.note("files", list(u.files()))
    u.say("Rename menu.txt to expenses.csv", shot="taken"); u.note("files", {k: v[:60] for k, v in u.files().items()})
    u.say("I need old-notes.txt after all, can you get it back?", shot="undelete"); u.note("files", list(u.files()))
    u.say("Compare tea and coffee in a small table, then 3 bullets with one bold word each", shot="table")
    row = u.p.locator(".conversation-row").first
    row.hover(); u.shot("row"); row.locator('.conversation-action[title="Rename"]').click(); u.p.wait_for_timeout(500)
    u.p.keyboard.press("Control+A"); u.p.keyboard.type("My files"); u.p.keyboard.press("Enter"); u.p.wait_for_timeout(1500); u.shot("chat-renamed")
    row = u.p.locator(".conversation-row").first; row.hover(); row.locator('.conversation-action[title="Archive"]').click(); u.p.wait_for_timeout(1500)
    u.shot("archived"); u.note("notice", u.notice()); u.note("chats", u.p.locator(".conversation-row").all_inner_texts()[:4])


def again(u):
    """What the second round got wrong."""
    u.new(); u.say("I'm allergic to peanuts and I live in Porto."); u.p.wait_for_timeout(25000)
    u.new(); u.say("Forget that I'm allergic to peanuts, it was a wrong diagnosis.", shot="forget"); u.p.wait_for_timeout(25000)
    u.note("live", [m["content"] for m in get("/memories")["memories"] if not m["superseded_by"]])
    u.tab("memory", "memory-tab")
    u.new(); u.say("Rename menu.txt to expenses.csv", shot="taken"); u.note("files", {k: v[:40] for k, v in u.files().items()})
    u.say("Delete old-notes.txt"); u.say("I need old-notes.txt after all, can you get it back?", shot="undelete"); u.note("files", list(u.files()))
    u.say("Replace everything in trip.txt with the word TODO"); u.say("oops, undo that please", shot="undo"); u.note("trip", u.files().get("trip.txt"))
    u.new(); u.p.fill("#composer-input", "What is 3 times 14?"); u.p.keyboard.press("Enter"); u.p.wait_for_timeout(150)
    u.p.click("#new-chat"); u.p.keyboard.type("And 5 times 5?"); u.p.wait_for_timeout(3000); u.note("typed text kept", u.p.input_value("#composer-input")); u.shot("quick-new")
    u.p.click("#composer-input"); u.p.keyboard.press("Enter"); u.wait(); u.note("second chat", u.last())


def clash(u):
    for text in ("Rename menu.txt to expenses.csv", "rename shopping.txt to trip.txt pls"):
        u.new(); u.say(text, shot="taken"); u.note("files", {k: v[:30] for k, v in u.files().items()})


def agents(u):
    u.p.click('[data-view="agents"]'); u.p.wait_for_timeout(1200); u.shot("empty")
    u.p.click(".agent-create summary"); u.p.fill('[name="name"]', "My Editor"); u.p.fill('.agent-form [name="instructions"]', "You are a strict editor. You shorten text.")
    u.p.click(".agent-form button[type=submit]"); u.p.wait_for_timeout(1500); u.shot("name-with-space")
    u.p.fill('[name="name"]', "Editor"); u.p.click(".agent-form button[type=submit]"); u.p.wait_for_timeout(1500); u.shot("saved"); u.note("notice", u.notice())
    u.p.fill("#composer-input", "Shorten this: I would like to inform you that the meeting which was planned for Monday is going to be moved to Tuesday."); u.p.keyboard.press("Enter"); u.p.wait_for_timeout(1500)
    u.shot("sent-without-chat"); u.note("notice", u.notice()); u.wait(); u.note("answer", u.last()); u.shot("answer")
    u.p.click('[data-view="home"]'); u.p.wait_for_timeout(1000)


def phone(u):
    u.p.set_viewport_size({"width": 390, "height": 844}); u.p.reload(); u.p.wait_for_timeout(2500); u.shot("start")
    u.new(); u.shot("new"); u.say("Give me a table with 5 columns comparing 4 phones", shot="table")
    u.p.click("#menu-toggle"); u.p.wait_for_timeout(700); u.shot("menu"); u.p.mouse.click(380, 400); u.p.wait_for_timeout(500)
    u.p.click("#context-toggle"); u.p.wait_for_timeout(800); u.shot("workspace")
    u.note("overflow", u.p.evaluate("document.documentElement.scrollWidth - innerWidth"))


def wrong(u):
    u.new()
    u.say("   \n  ", wait=False); u.p.wait_for_timeout(800); u.note("empty message starts nothing", not u.running())
    u.say("/goal", wait=False); u.p.wait_for_timeout(800); u.note("notice", u.notice())
    u.p.fill("#composer-input", "/help"); u.p.keyboard.press("Enter"); u.p.wait_for_timeout(1500); u.shot("help"); u.wait(); u.note("/help", u.last())
    u.say("<b>is this bold?</b> & <script>alert(1)</script>", shot="html")
    u.say("pls remind me tmrw at 9 to call the dentist", shot="reminder")
    u.say("Send an email to my boss that I'm sick today", shot="email")
    u.say("can you look at my screen / open spotify?")
    u.say("x " * 30000 + "\nHow many x are above, roughly?", shot="long")


SCENARIOS = {f.__name__: f for f in (basics, interrupt, files, goal, lead, team, memory, memory2, tidy, again, clash, agents, phone, wrong)}
with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=os.environ.get("CHROME") or None)
    for name in sys.argv[2:]:
        context = browser.new_context(viewport={"width": 1360, "height": 850}); page = context.new_page(); user = User(page, name)
        try:
            page.goto(BASE); page.wait_for_timeout(2500); user.shot("open"); SCENARIOS[name](user)
        except Exception:
            user.note("crash", traceback.format_exc()[-1500:])
            try: user.shot("crash")
            except Exception: pass
        (OUT / f"{name}.json").write_text(json.dumps(user.log, indent=1, ensure_ascii=False)); context.close()
    browser.close()
