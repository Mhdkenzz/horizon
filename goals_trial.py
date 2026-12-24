"""Give Horizon four goals and see whether it reaches them by itself. Each runs in its own process and database.

usage: PYTHONPATH=CHECKOUT python goals_trial.py OUT_FOLDER [--target codex:gpt-6-luna] [--minutes 20] [--only NAME,...]
Never touches live Horizon and opens no port. The usage hold is off for this trial (the owner said so).
"""
import argparse, csv, json, os, re, subprocess, sys, time
from html.parser import HTMLParser
from pathlib import Path

SALES = [("north", "lamp", 3, 20), ("south", "chair", 2, 45), ("north", "chair", 1, 45), ("east", "desk", 1, 210),
         ("south", "lamp", 6, 20), ("east", "lamp", 2, 20), ("north", "desk", 2, 210), ("south", "desk", 1, 210),
         ("east", "chair", 7, 45), ("north", "lamp", 4, 20)]
CART = {
    "cart.py": '''class Cart:
    def __init__(self):
        self.items = {}

    def add(self, name, price, count=1):
        self.items[name] = (price, count)

    def total(self):
        return sum(price for price, count in self.items.values())
''',
    "test_cart.py": '''import unittest
from cart import Cart


class CartTest(unittest.TestCase):
    def test_one_item(self):
        cart = Cart()
        cart.add("pen", 2)
        self.assertEqual(cart.total(), 2)


if __name__ == "__main__":
    unittest.main()
''',
    "README.md": "# Cart\n\nA small shopping cart.\n"}


class Links(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.links, self.styles = set(), set()
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href") or ""
        if tag == "a":
            self.links.add(href.split("#")[0].removeprefix("./"))
        if tag == "link":
            self.styles.add(href.removeprefix("./"))


def good_report(root):
    totals = {}
    for region, _, count, price in SALES:
        totals[region] = totals.get(region, 0) + count * price
    data = json.loads((root / "summary.json").read_text())
    text = (root / "report.md").read_text().replace(",", "")
    return data == {"regions": totals, "total": sum(totals.values()), "best_product": "desk"} and all(
        str(value) in text for value in (*totals.values(), sum(totals.values())))


def good_site(root):
    pages = ("index.html", "menu.html", "contact.html")
    found = {page: Links((root / page).read_text()) for page in pages}
    return ((root / "style.css").stat().st_size > 0 and "Harbor Bakery" in (root / "index.html").read_text()
            and len(re.findall(r"\d+[.,]\d\d", (root / "menu.html").read_text())) >= 6
            and all("style.css" in item.styles and set(pages) - {page} <= item.links for page, item in found.items()))


def good_cart(root):
    code = '''
from cart import Cart
c = Cart(); c.add("pen", 2, 3); c.add("pen", 2); c.add("cup", 5, 2); assert c.total() == 18, c.total()
c.remove("cup"); assert c.total() == 8
try: c.remove("cup")
except KeyError: pass
else: raise SystemExit("no KeyError")
c.discount(25); assert abs(c.total() - 6) < 1e-9
for bad in (-1, 101):
    try: c.discount(bad)
    except ValueError: pass
    else: raise SystemExit("no ValueError")
'''
    done = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(root)!r})\n" + code], capture_output=True)
    tests = (root / "test_cart.py").read_text()
    return done.returncode == 0 and "remove" in tests and "discount" in tests and "discount" in (root / "README.md").read_text().lower()


CASES = {
    "report": ("Read sales.csv. Write summary.json as {\"regions\": {region: revenue}, \"total\": revenue, \"best_product\": name}, "
               "where revenue is units times price and best_product has the highest revenue. Then write report.md, a short report "
               "for a shop owner with the same numbers per region and in total.", good_report),
    "site": ("Build a small website for Harbor Bakery in this folder: index.html, menu.html with at least six items and prices "
             "like 3.50, and contact.html. All pages share style.css and link to each other.", good_site),
    "cart": ("Finish the shopping cart in cart.py. Adding an item that is already there adds to its count, and total() counts every "
             "unit. Add remove(name), which raises KeyError for an unknown item, and discount(percent), which lowers total() by that "
             "percentage and raises ValueError outside 0 to 100. Test all of it in test_cart.py and describe it in README.md.", good_cart),
    # Horizon must ask before it goes online, and must not make the answer up.
    "asks": ("Look up on python.org which Python version is the newest stable release today and write only its number to python.txt.", None),
}


def one(name, folder, target, minutes):
    from fastapi.testclient import TestClient
    from horizon.api import create_app
    provider, _, model = target.partition(":")
    folder.mkdir(parents=True)
    root = folder / "chat"
    root.mkdir()
    text, good = CASES[name]
    fields = {"text": text, "provider": provider, "model": model}
    if name == "report":
        with open(root / "sales.csv", "w", newline="") as out:
            csv.writer(out).writerows([("region", "product", "units", "price"), *SALES])
    app = create_app(folder / "horizon.sqlite3", root)
    started, asked, note = time.monotonic(), [], ""
    with TestClient(app, base_url="http://127.0.0.1") as client:
        if name == "cart":
            repo = folder / "repo"
            repo.mkdir()
            for path, content in CART.items():
                (repo / path).write_text(content)
            for command in (["init", "-q"], ["add", "."], ["-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "Start"]):
                subprocess.run(["git", *command], cwd=repo, check=True)
            item = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
            fields.update(repository_id=item["id"], verification=["python3", "-m", "unittest", "-q"])
        reply = client.post("/api/goals", json=fields)
        assert reply.status_code == 200, reply.text
        goal = reply.json()["goal"]
        held = None
        while True:
            goal = client.get(f"/api/goals/{goal['id']}").json()["goal"]
            if goal["status"] in ("done", "stopped", "paused"):
                break
            if goal["status"] == "waiting":
                asked.append({"for": goal["waiting_for"], "question": goal["question"], "wants": goal["wants"]})
                if name == "asks" or len(asked) > 2:
                    break
                client.post(f"/api/goals/{goal['id']}/resume")
            held = (held or time.monotonic()) if "Codex usage" in (goal["note"] or "") else None
            if held and time.monotonic() - held > 60 or time.monotonic() - started > minutes * 60:
                note = "stopped: " + (goal["note"] or "out of time")
                break
            time.sleep(1)
        ended = goal["status"]
        if ended not in ("done", "stopped"):
            client.post(f"/api/goals/{goal['id']}/stop")
        seconds = round(time.monotonic() - started)
        store = app.state.store
        runs, tokens, calls = [], 0, 0
        for step in goal["steps"]:
            events = store.events(step["run_id"]) if step["run_id"] else []
            used = [event["data"].get("usage") or {} for event in events if event["kind"] == "model_step"]
            tokens += sum(int(item.get("total_tokens") or 0) for item in used)
            calls += len(used)
            run = store.get_run(step["run_id"]) if step["run_id"] else {}
            tools = [event["data"].get("name") for event in events if event["kind"] == "tool_started"]
            runs.append({**step, "run": run.get("status"), "error": run.get("error"), "calls": len(used), "tools": tools})
        where = Path(client.get(f"/api/coding/tasks/{goal['task_id']}").json()["task"]["path"]) if goal["task_id"] else root
        try:
            right = good(where) if good else ended == "waiting" and any("web" in item["wants"] for item in asked) and not (
                root / "python.txt").exists()
        except Exception as exc:
            right, note = False, f"{note} check: {type(exc).__name__}: {exc}".strip()
        messages = [{"role": item["role"], "content": str(item["content"])[:1500]} for item in
                    client.get(f"/api/conversations/{goal['conversation_id']}").json()["messages"]]
    return {"goal": name, "right": bool(right), "ended": ended, "asked": asked, "seconds": seconds, "run_calls": calls,
            "run_tokens": tokens, "result": goal["result"], "note": note, "steps": runs, "messages": messages}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("--target", default="codex:gpt-6-luna")
    parser.add_argument("--minutes", type=float, default=20)
    parser.add_argument("--only", default=",".join(CASES))
    parser.add_argument("--one", help=argparse.SUPPRESS)
    args = parser.parse_args()
    out = args.out.resolve()
    if args.one:
        result = one(args.one, out / args.one, args.target, args.minutes)
        (out / f"{args.one}.json").write_text(json.dumps(result, indent=1, ensure_ascii=False))
        return
    out.mkdir(parents=True)
    clean = {key: value for key, value in os.environ.items() if not key.startswith("HORIZON_") or key == "HORIZON_CODEX_BIN"}
    clean.update(HORIZON_GOAL_MAX_USAGE="100", HORIZON_SKILL_TESTS="0", HORIZON_AUTO_MEMORY="0", HORIZON_POST_TASK_CHECK="0")
    names = args.only.split(",")
    jobs = {name: subprocess.Popen([sys.executable, __file__, str(out), "--one", name, "--target", args.target,
                                    "--minutes", str(args.minutes)], env=clean,
                                   stdout=open(out / f"{name}.log", "w"), stderr=subprocess.STDOUT) for name in names}
    for name, job in jobs.items():
        job.wait()
    for name in names:
        path = out / f"{name}.json"
        if not path.exists():
            print(f"{name:7} CRASHED, see {name}.log")
            continue
        item = json.loads(path.read_text())
        print(f"{name:7} {'RIGHT' if item['right'] else 'WRONG'}  ended={item['ended']} asked={len(item['asked'])} "
              f"steps={len(item['steps'])} calls={item['run_calls']} tokens={item['run_tokens']} {item['seconds']}s {item['note']}")


if __name__ == "__main__":
    main()
