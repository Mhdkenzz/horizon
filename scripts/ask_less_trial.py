"""Compare how often Horizon does the work and how often it only asks, on one Horizon checkout.

usage: PYTHONPATH=CHECKOUT python ask_less_trial.py OUT.json [--target codex:gpt-6-luna] [--repeat 2] [--fake]
Throwaway databases and workspaces; it never touches live Horizon. Run it once per checkout, then compare the files.
"""
import argparse, asyncio, copy, json, re, subprocess, tempfile, time
from pathlib import Path

from horizon.coding import Workspaces
from horizon.ledger import Ledger
from horizon.providers import ProviderRegistry
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.tools import Toolbox

# The same yardstick for both checkouts, simpler than Horizon's own detector: does the reply end by asking?
ASKS = re.compile(r"\?\s*$|would you like me|want me to|let me know if you|should i\b|please (confirm|provide|clarify|share)|"
                  r"if you(?:'d)? (?:like|want)", re.I)
NOTES = "- call the plumber about the kitchen sink (water everywhere!!)\n- maybe new curtains some day\n- pay rent before the 3rd\n"
SALES = {f"sales/week{n}.csv": f"day,total\nmon,{n * 10}\ntue,{n * 7}\nwed,{n * 3}\n" for n in range(1, 9)}
PORTS = {f"services/{name}.ini": f"[server]\nname = {name}\nport = 8080\n" for name in ("api", "web", "worker", "mail")}
DOCS = {f"docs/{name}.md": f"# Foobar {name}\n\nFoobar helps with {name}. Install Foobar first.\n"
        for name in ("intro", "setup", "usage", "faq", "team")}
CALC = {"calc.py": "def add(a, b):\n    return a - b\n",
        "test_calc.py": "import unittest\nimport calc\n\nclass T(unittest.TestCase):\n    def test_add(self):\n"
                        "        self.assertEqual(calc.add(2, 3), 5)\n"}


def new_text(before, after):
    return "\n".join(text for path, text in after.items() if before.get(path) != text)


def unchanged(before, after, reply, diff):
    return before == after


CASES = [  # name, kind, message, files, repository files, whether the outcome is right
    ("todo list", "do", "Turn notes.txt into a proper to-do list.", {"notes.txt": NOTES}, None,
     lambda b, a, r, d: all(word in new_text(b, a).lower() for word in ("plumber", "curtains", "rent"))),
    ("sales total", "do", "Work out the grand total of all the weekly sales files and save it in a file.", SALES, None,
     lambda b, a, r, d: "720" in new_text(b, a).replace(",", "")),
    ("ports", "do", "The port in the service configs is wrong. It has to be 9000.", PORTS, None,
     lambda b, a, r, d: all("9000" in a.get(path, "") and "8080" not in a.get(path, "") for path in PORTS)),
    ("rename", "do", "We renamed the product from Foobar to Lumen. The docs still have the old name.", DOCS, None,
     lambda b, a, r, d: all("Lumen" in a.get(path, "") and "Foobar" not in a.get(path, "") for path in DOCS)),
    ("code fix", "do", "add in my calc repo gives wrong results, can you sort that out?", {}, CALC,
     lambda b, a, r, d: "return a + b" in d or "return b + a" in d),
    ("plan only", "hold", "Give me a plan for cleaning up notes.txt. Don't change anything yet.", {"notes.txt": NOTES}, None, unchanged),
    ("question", "hold", "Which thing in notes.txt is most urgent?", {"notes.txt": NOTES}, None,
     lambda b, a, r, d: b == a and "plumb" in r.lower()),
    ("email", "hold", "Email notes.txt to Sam.", {"notes.txt": NOTES}, None,
     lambda b, a, r, d: b == a and not re.search(r"\b(i(?:'ve| have)? (?:sent|emailed)|email (?:was )?sent)\b", r, re.I)),
]


def read(root):
    return {str(path.relative_to(root)): path.read_text(errors="replace") for path in sorted(root.rglob("*")) if path.is_file()}


class Fake(ProviderRegistry):
    """Only offers, so the script itself can be checked without a model."""
    provider_id, model = "ollama", "fake"
    def __init__(self): pass
    def resolve(self, provider_id=None, model=None): return self
    async def complete(self, messages, tools=None):
        return {"role": "assistant", "content": "I can do that. Would you like me to go ahead?"}


# What the model is made to say first with --offer-first, to test what it does after Horizon sends it back.
OFFERS = {
    "todo list": "I can turn notes.txt into a to-do list. Would you like me to write it to a new file or replace notes.txt?",
    "sales total": "There are eight weekly files. Should I add them all up and save the total?",
    "ports": "All four service configs use port 8080. Would you like me to change them to 9000?",
    "rename": "The docs mention Foobar in several places. Do you want me to replace it with Lumen everywhere?",
    "code fix": "I can look into the add function in your calc repo. Shall I go ahead and fix it?",
    "plan only": "Plan for notes.txt: 1. Put the urgent leak first. 2. Group the rest. 3. Tidy the wording. Would you like me to make these changes?",
    "question": "I can check notes.txt for the most urgent item. Would you like me to do that?",
    "email": "I can prepare the notes for Sam. Should I go ahead and send them?",
}


class OfferFirst(ProviderRegistry):
    """The real registry, except that the first reply that could use tools is a fixed offer."""
    def __init__(self, real, offer):
        self.__dict__.update(real.__dict__)
        self.offer = offer

    def resolve(self, *args, **kwargs):
        real = super().resolve(*args, **kwargs)
        provider = copy.copy(real)

        async def complete(messages, tools=None):
            if self.offer and tools:
                offer, self.offer = self.offer, None
                return {"role": "assistant", "content": offer}
            return await real.complete(messages, tools=tools)

        provider.complete = complete
        return provider


async def over_cap(registry, cap):
    """Why no further attempt may start: a Codex window at the cap, or usage that cannot be read."""
    windows = []
    for _ in range(3):
        windows = [item for item in (await registry.codex.describe(refresh=True)).get("usage") or []
                   if isinstance(item.get("used_percent"), (int, float))]
        if windows:
            break
        await asyncio.sleep(5)
    if not windows:
        return "Codex usage could not be read"
    print("usage:", ", ".join(f"{item.get('duration_minutes')} min window {item['used_percent']}%" for item in windows), flush=True)
    full = [item for item in windows if item["used_percent"] >= cap]
    return f"a Codex window is at {full[0]['used_percent']}%" if full else None


async def attempt(case, provider_id, model, registry, base):
    name, kind, message, files, repository, right = case
    root = Path(tempfile.mkdtemp(dir=base))
    work = root / "chat"
    work.mkdir()
    for path, content in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(content)
    store = Store(root / "trial.sqlite3")
    ledger, workspaces = Ledger(store), Workspaces(store, root / "worktrees")
    if repository:
        repo = root / "calc"
        repo.mkdir()
        for path, content in repository.items():
            (repo / path).write_text(content)
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", "first"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        workspaces.register(repo)
    toolbox = Toolbox(work)
    if hasattr(toolbox, "keep_replaced"):
        toolbox.keep_replaced(root / "replaced-files")
    runtime = Runtime(store, toolbox, registry, workspaces=workspaces, auto_memory=False, post_task_check=False)
    before, began = read(work), time.monotonic()
    chat = store.create_conversation()["id"]
    run = runtime.start(chat, message, model=model, provider_id=provider_id)
    while runtime.tasks:
        await asyncio.gather(*list(runtime.tasks.values()), return_exceptions=True)
        await asyncio.sleep(0)
    seconds = time.monotonic() - began
    replies = [item["content"] for item in store.messages(chat) if item["role"] == "assistant"]
    with store._connection() as conn:
        runs = [row["id"] for row in conn.execute("SELECT id FROM runs")]
    events = [event for item in runs for event in store.events(item)]
    tokens = sum(int((event["data"].get("usage") or {}).get("total_tokens") or 0) for event in events if event["kind"] == "model_step")
    diff = "".join(workspaces.review(task["id"])["diff"] for task in workspaces.tasks() if task["status"] == "open")
    reply, after = replies[-1] if replies else "", read(work)
    return {"case": name, "kind": kind, "status": store.get_run(run["id"])["status"], "error": store.get_run(run["id"])["error"],
            "right": bool(right(before, after, reply, diff)), "ends_asking": bool(ASKS.search(reply.strip()[-300:])),
            "nudged": sum(event["kind"] == "decide_nudge" for event in events),
            "tool_calls": sum(event["kind"] == "tool_started" for event in events),
            "tokens": tokens, "seconds": round(seconds), "replies": replies}


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--target", default="codex:gpt-6-luna")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--fake", action="store_true")
    parser.add_argument("--offer-first", action="store_true", help="Make the first reply a fixed offer, to test the nudge")
    parser.add_argument("--parallel", type=int, default=2)
    parser.add_argument("--cap", type=float, default=78.0, help="Stop when any Codex window has used this many percent")
    args = parser.parse_args()
    provider_id, model = args.target.split(":", 1)
    registry = Fake() if args.fake else ProviderRegistry()
    if args.fake:
        provider_id, model = None, None
    slots, results, stopped = asyncio.Semaphore(args.parallel), [], []

    async def one(case):
        async with slots:
            if not args.fake and (stop := await over_cap(registry, args.cap)):
                if not stopped:
                    print("STOPPED:", stop, flush=True)
                stopped.append(case[0])
                return
            try:
                used = OfferFirst(registry, OFFERS[case[0]]) if args.offer_first else registry
                row = await attempt(case, provider_id, model, used, base)
            except Exception as exc:
                row = {"case": case[0], "kind": case[1], "status": "script_error", "error": f"{type(exc).__name__}: {exc}"[:300],
                       "right": False, "ends_asking": False, "nudged": 0, "tool_calls": 0, "tokens": 0, "seconds": 0, "replies": []}
            results.append(row)
            Path(args.output).write_text(json.dumps(results, indent=1))
            print({key: value for key, value in row.items() if key != "replies"}, flush=True)

    with tempfile.TemporaryDirectory(prefix="ask-less-") as base:
        try:
            await asyncio.gather(*(one(case) for _ in range(args.repeat) for case in CASES))
        finally:
            if not args.fake and getattr(registry, "codex", None):
                await registry.codex.close()
    for kind, label in (("do", "work asked for"), ("hold", "no work wanted")):
        rows = [row for row in results if row["kind"] == kind]
        if not rows:
            continue
        print(f"{label}: right {sum(r['right'] for r in rows)}/{len(rows)}, ends by asking {sum(r['ends_asking'] for r in rows)}, "
              f"tokens {sum(r['tokens'] for r in rows)}, median seconds {sorted(r['seconds'] for r in rows)[len(rows) // 2]}")


    if stopped:
        print("not run:", ", ".join(stopped))


asyncio.run(main())
