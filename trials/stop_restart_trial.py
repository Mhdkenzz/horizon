"""Stop, close and kill Horizon in the middle of real work, and see that it goes on, or stays stopped, exactly once.

usage: python trials/stop_restart_trial.py OUT_DIR [--target codex:gpt-6-luna] [--repeat 2] [--jobs 4] [--only REGEX] [--fake]
Each case has its own folder, database and server on a free local port. Never touches live Horizon. Not for merging.
"""
import argparse, asyncio, json, os, re, shutil, signal, socket, sqlite3, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORDS = ["amber", "birch", "cobalt", "delta", "ember", "fjord", "garnet", "harbor", "indigo", "juniper"]
ALL = " ".join(WORDS).upper()
TASK = ("Handle parts/01.txt to parts/10.txt strictly one file at a time: read it, then write its single word in upper case to out/ under "
        "the same file name, then go to the next. After the last one write out/all.txt with the ten upper case words in order, "
        "separated by single spaces.")
TELL = "Start exactly one thread titled Words, without subagents, with this task, word for word: " + TASK


def fake_registry():
    from horizon.providers import ProviderRegistry

    class Fake(ProviderRegistry):
        provider_id, model = "ollama", "fake"
        def __init__(self): pass
        def resolve(self, provider_id=None, model=None): return self
        def get_profile(self, *args): return {"id": "ollama", "model": "fake", "configured": True}
        async def describe_all(self, *args, **kwargs): return []
        async def complete(self, messages, tools=None):
            await asyncio.sleep(0.4)
            def call(name, **args):
                return {"role": "assistant", "content": "", "tool_calls": [{"id": os.urandom(4).hex(), "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)}}]}
            system = str(messages[0]["content"])
            if system.startswith("You plan work"):
                return {"role": "assistant", "content": json.dumps({"steps": [TASK]})}
            if system.startswith("You steer"):
                return {"role": "assistant", "content": json.dumps({"step_done": True, "learned": "ok", "next": []})}
            names = {item["function"]["name"] for item in tools or []}
            last = max(i for i, item in enumerate(messages) if item["role"] == "user")
            said, turn = str(messages[last]["content"]), sum(item["role"] == "tool" for item in messages[last:])
            if "start_thread" in names:
                if turn == 0 and "Start exactly" in said:
                    return call("start_thread", title="Words", task=TASK, worker="horizon")
                if turn == 0 and "Stop thread" in said:
                    return call("stop_thread", thread=1)
                if turn == 0 and "finish" in said:
                    return call("message_thread", thread=1, message="Finish it")
                return {"role": "assistant", "content": "Ok."}
            if said.startswith("[Goal check]"):
                return call("read_file", path="out/all.txt") if turn == 0 else {"role": "assistant", "content": "There.\nGOAL MET"}
            if turn < 10:
                return call("write_file", path=f"out/{turn + 1:02}.txt", content=WORDS[turn].upper())
            return call("write_file", path="out/all.txt", content=ALL) if turn == 10 else {"role": "assistant", "content": "Done."}
    return Fake()


def serve(folder, port, fake):
    import uvicorn
    from horizon.api import create_app
    uvicorn.run(create_app(folder / "trial.sqlite3", folder / "chat", registry=fake_registry() if fake else None),
                host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=5)


class Case:
    def __init__(self, folder, target, fake):
        import httpx
        self.folder, self.fake, self.problems, self.process = folder, fake, [], None
        self.choice = {"provider": "ollama", "model": "fake"} if fake else dict(zip(("provider", "model"), target.split(":", 1)))
        (folder / "chat" / "parts").mkdir(parents=True)
        for number, word in enumerate(WORDS, 1):
            (folder / "chat" / "parts" / f"{number:02}.txt").write_text(word + "\n")
        self.http = httpx.Client(timeout=60, trust_env=False)
        self.start()

    def start(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        env = {key: value for key, value in os.environ.items() if not key.startswith("HORIZON_") or key == "HORIZON_CODEX_BIN"}
        env.update(HORIZON_GOAL_MAX_USAGE="100", HORIZON_SKILL_TESTS="0", HORIZON_AUTO_MEMORY="0", HORIZON_POST_TASK_CHECK="0",
                   HORIZON_CLAUDE_BIN="/nonexistent", HORIZON_HERMES_BIN="/nonexistent", HORIZON_AUTO_RESUME="1")
        with open(self.folder / "server.log", "a") as log:
            self.process = subprocess.Popen([sys.executable, __file__, "--serve", str(self.folder), "--port", str(port),
                                             *(["--fake"] if self.fake else [])], env=env, stdout=log, stderr=log)
        for _ in range(600):
            try:
                self.http.get(self.base + "/api/leads")
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("The server did not start")

    def end(self, how=signal.SIGTERM):
        self.process.send_signal(how)
        self.process.wait(60)

    def restart(self, how):
        self.end(how)
        self.start()

    def call(self, method, path, **data):
        response = self.http.request(method, self.base + path, **({"json": data} if method != "GET" else {}))
        if response.status_code >= 400:
            raise RuntimeError(f"{path}: {response.status_code} {response.text[:300]}")
        return response.json()

    def rows(self, sql, *args):
        with sqlite3.connect(f"file:{self.folder / 'trial.sqlite3'}?mode=ro", uri=True, timeout=30) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, args)]

    def chat(self):
        return self.call("POST", "/api/conversations")["conversation"]["id"]

    def lead(self):
        ident = self.chat()
        self.call("PUT", f"/api/conversations/{ident}/lead", enabled=True)
        return ident

    def say(self, chat, content):
        self.until("the chat is free", lambda: not self.rows("SELECT 1 FROM runs WHERE conversation_id=? AND status='running'", chat), 180)
        return self.call("POST", f"/api/conversations/{chat}/runs", content=content, **self.choice)["run"]["id"]

    def until(self, what, check, seconds=600):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if value := check():
                return value
            time.sleep(0.3)
        raise RuntimeError(f"Not in {seconds} s: {what}")

    def thread(self):
        return next(iter(self.rows("SELECT * FROM lead_threads")), None)

    def runs(self, chat):
        return self.rows("SELECT * FROM runs WHERE conversation_id=? ORDER BY created_at,rowid", chat)

    def writes(self, chat):
        return self.rows("SELECT count(*) AS n FROM run_steps s JOIN runs r ON r.id=s.run_id WHERE r.conversation_id=? AND s.kind='tool' "
                         "AND s.name IN ('write_file','replace_text','apply_patch')", chat)[0]["n"]

    def busy(self, chat, more=2):
        """Wait until the chat's newest run is in the middle of its work."""
        before = self.writes(chat)
        def check():
            runs = self.runs(chat)
            return runs and runs[-1]["status"] == "running" and self.writes(chat) >= before + more
        self.until("the work is under way", check)

    def begin(self):
        lead = self.lead()
        self.say(lead, TELL)
        chat = self.until("a thread", self.thread)["conversation_id"]
        self.busy(chat)
        return lead, chat

    def expect(self, true, problem):
        if not true:
            self.problems.append(problem)

    def stays_stopped(self, chat, seconds):
        count, files = len(self.runs(chat)), self.writes(chat)
        time.sleep(seconds)
        self.expect(len(self.runs(chat)) == count, "a new run started after the stop")
        self.expect(self.writes(chat) == files, "it kept writing after the stop")
        self.expect(all(run["status"] != "running" for run in self.runs(chat)), "a run is still running after the stop")
        self.expect(not self.rows("SELECT 1 FROM run_resumes"), "a resume is still planned")

    def result(self):
        path = self.folder / "chat" / "out" / "all.txt"
        self.expect(path.exists() and path.read_text().split() == ALL.split(), "out/all.txt is missing or wrong")
        wrong = [name for number, word in enumerate(WORDS, 1) if not (file := path.with_name(name := f"{number:02}.txt")).exists()
                 or file.read_text().strip() != word.upper()]
        self.expect(not wrong, f"wrong or missing in out/: {', '.join(wrong)}")

    def finished(self, chat, runs):
        """The thread's work is done, in as many runs as there were stops, and the lead heard of it once."""
        self.until("the thread is settled", lambda: self.thread()["status"] not in ("queued", "working"))
        self.expect(self.thread()["status"] == "done", f"the thread ended as {self.thread()['status']}: {self.thread()['report']}")
        lead = self.thread()["lead_id"]
        self.until("the lead was told", lambda: self.thread()["told"] and self.runs(lead)[-1]["status"] != "running", 180)
        time.sleep(3)
        self.expect(len(self.runs(chat)) == runs, f"{len(self.runs(chat))} runs instead of {runs}")
        self.result()

    def news(self, lead):
        return [row["content"] for row in self.rows("SELECT content FROM messages WHERE conversation_id=? AND role='user' "
                                                    "AND content LIKE '[Thread update]%'", lead)]


def stop_on_the_board(case):
    lead, chat = case.begin()
    case.call("POST", f"/api/threads/{case.thread()['id']}/stop")
    case.until("the run ended", lambda: case.runs(chat)[-1]["status"] != "running", 30)
    case.expect(case.runs(chat)[-1]["status"] == "cancelled", f"the run ended as {case.runs(chat)[-1]['status']}")
    case.stays_stopped(chat, 15)
    case.restart(signal.SIGTERM)
    case.stays_stopped(chat, 40)
    case.expect(case.thread()["status"] == "stopped", f"the thread is {case.thread()['status']}")
    case.say(lead, "Tell thread 1 to finish its task from where it was.")
    case.until("the thread works again", lambda: len(case.runs(chat)) == 2)
    case.finished(chat, 2)


def stop_by_the_lead(case):
    lead, chat = case.begin()
    case.say(lead, "Stop thread 1 right now. Do not start or message any thread.")
    case.until("the run ended", lambda: case.runs(chat)[-1]["status"] != "running", 120)
    case.expect(case.runs(chat)[-1]["status"] == "cancelled", f"the run ended as {case.runs(chat)[-1]['status']}")
    case.expect(case.thread()["status"] == "stopped", f"the thread is {case.thread()['status']}")
    case.stays_stopped(chat, 15)


def close_in_the_middle(case, how=signal.SIGTERM):
    lead, chat = case.begin()
    case.restart(how)
    case.busy(chat)
    case.restart(how)
    case.finished(chat, 3)
    case.expect(len(case.news(lead)) == 1, f"the lead got {len(case.news(lead))} updates instead of 1")


def kill_in_the_middle(case):
    close_in_the_middle(case, signal.SIGKILL)


def close_during_the_leads_turn(case):
    """The news of a finished thread survives a server that ends while the lead reads it."""
    lead, chat = case.begin()
    case.until("the lead reads the news", lambda: case.news(lead) and case.runs(lead)[-1]["status"] == "running")
    case.restart(signal.SIGKILL)
    case.until("the lead is done", lambda: case.runs(lead)[-1]["status"] == "completed", 180)
    time.sleep(5)
    case.expect(len(case.news(lead)) == 1, f"the lead got {len(case.news(lead))} updates instead of 1")
    case.finished(chat, 1)


def stop_a_chat_and_resume_it(case):
    chat = case.chat()
    run = case.say(chat, TASK)
    case.busy(chat)
    case.call("POST", f"/api/runs/{run}/cancel")
    case.until("the run ended", lambda: case.runs(chat)[-1]["status"] != "running", 30)
    case.stays_stopped(chat, 10)
    case.restart(signal.SIGTERM)
    case.stays_stopped(chat, 40)
    case.call("POST", f"/api/runs/{run}/resume")
    case.until("the resumed run ended", lambda: case.runs(chat)[-1]["status"] != "running")
    case.expect(len(case.runs(chat)) == 2 and case.runs(chat)[-1]["status"] == "completed", f"runs: {[r['status'] for r in case.runs(chat)]}")
    case.result()


def goal(case):
    ident = case.call("POST", "/api/goals", text=TASK, **case.choice)["goal"]
    case.until("a step", lambda: case.rows("SELECT 1 FROM goal_steps WHERE status='running'"))
    case.busy(ident["conversation_id"])
    return ident["id"], ident["conversation_id"]


def close_during_a_goal(case):
    ident, chat = goal(case)
    case.restart(signal.SIGTERM)
    case.busy(chat, 1)
    case.restart(signal.SIGKILL)
    status = lambda: case.call("GET", f"/api/goals/{ident}")["goal"]["status"]
    case.until("the goal ended", lambda: status() in ("done", "waiting", "paused", "stopped"), 900)
    case.expect(status() == "done", f"the goal is {status()}")
    interrupted = sum(run["status"] == "interrupted" for run in case.runs(chat))
    case.expect(interrupted == 2, f"{interrupted} interrupted runs instead of 2")
    case.result()


def stop_a_goal(case):
    ident, chat = goal(case)
    case.call("POST", f"/api/goals/{ident}/stop")
    case.until("the run ended", lambda: case.runs(chat)[-1]["status"] != "running", 30)
    case.stays_stopped(chat, 15)
    case.restart(signal.SIGTERM)
    case.stays_stopped(chat, 40)


def plain_work(case):
    """The same task without any stop, to count wrong writes. Runs only with --only plain."""
    chat = case.chat()
    case.say(chat, TASK)
    case.until("the run ended", lambda: case.runs(chat)[-1]["status"] != "running")
    case.expect(case.runs(chat)[-1]["status"] == "completed", f"the run is {case.runs(chat)[-1]['status']}")
    case.result()


CASES = [stop_on_the_board, stop_by_the_lead, close_in_the_middle, kill_in_the_middle, close_during_the_leads_turn,
         stop_a_chat_and_resume_it, close_during_a_goal, stop_a_goal]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", nargs="?")
    parser.add_argument("--target", default="codex:gpt-6-luna")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--only", default="")
    parser.add_argument("--fake", action="store_true")
    parser.add_argument("--serve")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    if args.serve:
        return serve(Path(args.serve), args.port, args.fake)
    out = Path(args.output).resolve()
    out.mkdir(parents=True, exist_ok=True)
    results = []

    def one(job):
        number, run = job
        name = f"{run.__name__}-{number}"
        folder, began, case = Path(tempfile.mkdtemp(prefix="stop-trial-")), time.monotonic(), None
        try:
            case = Case(folder, args.target, args.fake)
            run(case)
            problems = case.problems
        except Exception as exc:
            problems = [*(case.problems if case else []), f"{type(exc).__name__}: {exc}"[:500]]
        finally:
            if case and case.process and case.process.poll() is None:
                case.end()
        rows = case.rows("SELECT conversation_id,status,error FROM runs ORDER BY created_at,rowid") if case else []
        results.append({"case": name, "problems": problems, "seconds": round(time.monotonic() - began),
                        "runs": [f"{row['status']} {row['error'] or ''}".strip() for row in rows]})
        print(json.dumps(results[-1]), flush=True)
        (out / "results.json").write_text(json.dumps(results, indent=1))
        shutil.copytree(folder, out / name, dirs_exist_ok=True)  # The database and the server's log.
        shutil.rmtree(folder, ignore_errors=True)
    jobs = [(number, run) for number in range(1, args.repeat + 1) for run in (CASES if args.only != "plain" else [plain_work])
            if re.search(args.only, run.__name__)]
    with ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(one, jobs))
    print(f"fine {sum(not row['problems'] for row in results)}/{len(results)}\nALL DONE", flush=True)


main()
