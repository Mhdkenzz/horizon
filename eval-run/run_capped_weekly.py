"""As run_capped.py, but also stops (exit code 3) near the same share of the weekly limit.

Run an eval suite on Codex one attempt at a time, staying under a share of the 5-hour usage limit.

usage: run_capped.py OUT_DIR SUITE TARGET [REPEAT] [CAP_PERCENT] [--check]
Every finished attempt is saved to OUT_DIR/attempts/. Starting it again skips those. Before each attempt it reads the
usage and, if the next attempt could cross the cap, waits for the reset. --check only prints the usage.
"""
import asyncio, datetime, json, sys, time
from pathlib import Path

from horizon import evaluation
from horizon.providers import ProviderRegistry

args = [a for a in sys.argv[1:] if a != "--check"]
out, suite_name, target = Path(args[0]), args[1], args[2]
repeat = int(args[3]) if len(args) > 3 else 1
cap = float(args[4]) if len(args) > 4 else 80.0
FIRST_COST = 8.0  # Assumed percent for one attempt until one has been measured.
MAX_WAITS = 8


def say(*words):
    line = f"{datetime.datetime.now():%m-%d %H:%M:%S} " + " ".join(map(str, words))
    print(line, flush=True)
    with open(out / "progress.txt", "a") as f:
        f.write(line + "\n")


async def usage(registry):
    """The 5-hour window: percent used and reset time. None when it can't be read."""
    for _ in range(3):
        windows = (await registry.codex.describe(refresh=True)).get("usage") or []
        short = [w for w in windows if (w.get("duration_minutes") or 0) <= 360 and w.get("duration_minutes")]
        if short:
            say("usage:", json.dumps(windows))
            week = max((w["used_percent"] for w in windows if (w.get("duration_minutes") or 0) > 360), default=None)
            if week is None or week + 2 >= cap:
                say(f"STOPPED: weekly usage is {week}%, and the cap is {cap}%")
                sys.exit(3)
            return short[0]
        await asyncio.sleep(20)
    return None


async def main():
    (out / "attempts").mkdir(parents=True, exist_ok=True)
    registry = ProviderRegistry(timeout=600)
    suite = evaluation.load_suite(suite_name)
    largest, waits = 0.0, 0
    try:
        if "--check" in sys.argv:
            return print(await usage(registry))
        plan = [(task, n) for n in range(1, repeat + 1) for task in suite["tasks"]]
        index = 0
        while index < len(plan):
            task, n = plan[index]
            path = out / "attempts" / f"{task['name']}-{n}.json"
            if path.exists():
                index += 1
                continue
            before = await usage(registry)
            if before is None:
                return say("STOPPED: the 5-hour usage can't be read, so the cap can't be kept")
            margin = max(FIRST_COST if not largest else 3.0, 1.5 * largest)
            if before["used_percent"] + margin >= cap:
                waits += 1
                if waits > MAX_WAITS or not before.get("resets_at"):
                    return say("STOPPED: no room under the cap")
                seconds = max(60, before["resets_at"] - time.time() + 90)
                say(f"PAUSED at {before['used_percent']}% (next attempt may need {margin:.0f}%), {seconds / 60:.0f} min to reset")
                await asyncio.sleep(seconds)
                continue
            say("start", task["name"], n)
            one = {**suite, "tasks": [task]}
            report = await evaluation.evaluate(one, [target], registry=registry, repeat=1, jobs=1,
                                               workdir=str(out / "work"))
            attempt = report["attempts"][0]
            after = await usage(registry)
            if after and after["used_percent"] >= before["used_percent"]:
                largest = max(largest, after["used_percent"] - before["used_percent"])
            say("done", task["name"], n, json.dumps({k: attempt.get(k) for k in (
                "status", "graded", "failed_checks", "reviews", "review_tokens", "tokens", "seconds", "error", "infra_failure")}))
            if attempt.get("infra_failure"):
                (out / f"outage-{int(time.time())}.json").write_text(json.dumps(attempt, indent=1))
                waits += 1
                if waits > MAX_WAITS:
                    return say("STOPPED: repeated outages")
                await asyncio.sleep(120)
                continue
            path.write_text(json.dumps({"revision": report["horizon_revision"], **attempt}, indent=1))
            index += 1
        done = [json.loads((out / "attempts" / f"{task['name']}-{n}.json").read_text()) for task, n in plan]
        row = evaluation._row(done)
        (out / "report.json").write_text(json.dumps({"suite": suite_name, "target": target, "summary": row, "attempts": done}, indent=1))
        say("FINISHED", json.dumps(row))
    finally:
        await registry.codex.close()

asyncio.run(main())
