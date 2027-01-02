"""Goals: planned, done step by step and checked by the server without being prompted."""
import asyncio
import json
import os
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from horizon import fence, goals as goal_work, tools, workbench
from horizon.common import first_json
from horizon.goals import Goals, PLAN_PROMPT, REVIEW_PROMPT, RUN_CODE_ABILITY, says_met, suggested_goal
from horizon.ledger import Ledger
from horizon.providers import ProviderError
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.tools import Toolbox
from horizon.workbench import left_by_command

from test_ade import PATCH, ScriptedProvider, application, finish, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)

ADD = ["python3", "-c", "import calc; assert calc.add(2, 3) == 5"]


@pytest.mark.parametrize("prompt", [PLAN_PROMPT, REVIEW_PROMPT])
def test_goal_guidance_names_run_code_only_when_offered(prompt):
    from types import SimpleNamespace
    driver = object.__new__(goal_work.GoalDriver)
    chat, coding = {"task_id": None}, {"task_id": "task"}
    driver.runtime = SimpleNamespace(toolbox=SimpleNamespace(run_code_available=False))
    assert driver._with_abilities(chat, prompt) == prompt and "run Python" not in prompt
    driver.runtime.toolbox.run_code_available = True
    assert driver._with_abilities(chat, prompt).endswith(RUN_CODE_ABILITY)
    assert driver._with_abilities(coding, prompt) == prompt  # Its steps have the coding tools.


def test_goal_step_tools_allow_tracks_chat_code_setting():
    from types import SimpleNamespace
    driver = object.__new__(goal_work.GoalDriver)
    driver.runtime = SimpleNamespace(toolbox=SimpleNamespace(run_code_available=False))
    driver.goals = SimpleNamespace(steps=lambda _: [])
    goal = {"options": {}, "task_id": None, "text": "goal", "answers": [], "revision": 1}
    config = driver._config({**goal, "id": "goal"}, {"kind": "work", "id": "step"})
    assert "run_code" not in config["tools_allow"]
    driver.runtime.toolbox.run_code_available = True
    assert "run_code" in driver._config({**goal, "id": "goal"}, {"kind": "work", "id": "step"})["tools_allow"]


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(goal_work, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(goal_work, "BUSY_SECONDS", 0.02)
    monkeypatch.setattr(goal_work, "RETRY_SECONDS", (0.01, 0.01, 0.01))
    monkeypatch.setattr(goal_work, "USAGE_CHECK_SECONDS", 0.05)


def said(messages):
    """The current message of a run."""
    return next(item["content"] for item in reversed(messages) if item["role"] == "user")


class Worker(ScriptedProvider):
    """Scripts the plan, the reviews and the runs apart. A run's reply is chosen by its message and turn."""

    def __init__(self, plan, act, reviews=(), check="All there.\nGOAL MET", report=""):
        super().__init__(None)
        self.report = report
        self.plan, self.act, self.reviews, self.check = plan, act, list(reviews), check
        self.briefs, self.runs, self.tools = [], [], {}

    async def complete(self, messages, tools=None):
        system = messages[0]["content"]
        if system.startswith("You plan work"):
            self.briefs.append(("plan", json.loads(messages[1]["content"])))
            return self._say(self.plan)
        if system.startswith("You steer"):
            brief = json.loads(messages[1]["content"])
            self.briefs.append(("review", brief))
            return self._say(self.reviews.pop(0) if self.reviews else
                             {"step_done": True, "learned": "ok", "next": brief["planned_next"]})
        if system.startswith("An assistant just met"):
            self.briefs.append(("report", json.loads(messages[1]["content"])))
            return self._say(self.report)
        message = said(messages)
        self.tools[message] = {item["function"]["name"] for item in tools or []}
        start = max(index for index, item in enumerate(messages) if item["role"] == "user")
        turn = sum(item["role"] == "tool" for item in messages[start:])
        self.runs.append(message)
        if message.startswith(goal_work.CHECK_PREFIX) and self.check is not None:
            return use("search_code", query="x") if turn == 0 else text(self.check() if callable(self.check) else self.check)
        return self.act(message, turn, messages)

    @staticmethod
    def _say(value):
        if isinstance(value, BaseException):
            raise value
        return text(value if isinstance(value, str) else json.dumps(value))


def writes(message, turn, _):
    name = message.split()[-1].strip(".")
    return use("write_file", path=name, content="x") if turn == 0 else text(f"Wrote {name}.")


def serve(tmp_path, provider, **options):
    return TestClient(application(tmp_path, provider, **options), base_url="http://127.0.0.1")


def begin(client, goal="Make a.txt and b.txt", **fields):
    response = client.post("/api/goals", json={"text": goal, **fields})
    assert response.status_code == 200, response.text
    return response.json()["goal"]


def until(client, goal, *statuses, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        now = client.get(f"/api/goals/{goal['id']}").json()["goal"]
        if now["status"] in statuses:
            return now
        time.sleep(0.02)
    raise AssertionError(now)


def kinds(goal):
    return [(step["kind"], step["status"]) for step in goal["steps"]]


def test_goal_is_planned_done_and_checked_without_prompting(tmp_path):
    provider = Worker({"steps": ["Write a.txt", "Write b.txt"]}, writes)
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "done")
        assert kinds(goal) == [("work", "done"), ("work", "done"), ("check", "done")]
        assert goal["result"] == "All there."
        assert {path.name for path in (tmp_path / "chat").iterdir()} >= {"a.txt", "b.txt"}
        thread = client.get(f"/api/conversations/{goal['conversation_id']}").json()
        assert [m["content"] for m in thread["messages"] if m["role"] == "user"] == [
            "Make a.txt and b.txt", "[Goal step] Write a.txt", "[Goal step] Write b.txt", "[Goal check] Make a.txt and b.txt"]
        assert thread["conversation"]["title"] == "Make a.txt and b.txt"


def test_steps_get_no_web_commands_or_goal_tools_and_the_check_only_reads(tmp_path):
    provider = Worker({"steps": ["Write a.txt"]}, writes)
    with serve(tmp_path, provider) as client:
        until(client, begin(client), "done")
    step, check = provider.tools["[Goal step] Write a.txt"], provider.tools["[Goal check] Make a.txt and b.txt"]
    assert "write_file" in step and "read_file" in check
    assert not (step | check) & {"web_search", "web_fetch", "browser_open", "run_command", "start_goal"}
    assert "write_file" not in check


@pytest.mark.parametrize("reply,met", [
    ("All there.\nGOAL MET", True), ("The menu has eight items. GOAL MET", True), ("Fine.\n\n**GOAL MET**.", True),
    ("Prices are in. **GOAL MET**", True), ("NOT MET: b.txt is missing", False), ("GOAL MET\nNOT MET: no", False),
    ("I cannot say GOAL MET", False), ("NOT MET: the page. GOAL MET", False), ("", False)])
def test_the_verdict_may_follow_the_last_sentence(reply, met):
    assert says_met(reply) is met


def test_the_owner_gets_a_report_of_the_work(tmp_path):
    provider = Worker({"steps": ["Write a.txt"]}, writes, report={"report": "a.txt is ready. Its phone number is made up."})
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "done")
        thread = client.get(f"/api/conversations/{goal['conversation_id']}").json()
    assert goal["result"] == "a.txt is ready. Its phone number is made up."
    assert thread["messages"][-1]["content"] == "The goal is met. " + goal["result"]
    assert provider.briefs[-1][1]["work"] == [{"step": "Write a.txt", "report": "Wrote a.txt."}]


def test_the_owner_is_told_what_is_left_to_do(tmp_path):
    provider = Worker({"steps": ["Write a.txt"], "left": ["Email a.txt to Sam."]}, writes, [
        {"step_done": True, "next": ["Check the whole goal."]}], report={"report": "a.txt is ready."})
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client, "Write a.txt and email it to Sam"), "done")
        thread = client.get(f"/api/conversations/{goal['conversation_id']}").json()
    assert kinds(goal) == [("work", "done"), ("check", "done")]
    assert goal["result"] == "a.txt is ready.\n\nLeft for you: Email a.txt to Sam."
    assert thread["messages"][-1]["content"].startswith("I did everything I can for this goal. a.txt is ready.")


def test_what_a_step_left_open_reaches_the_last_check(tmp_path, repo, bubblewrap):  # noqa: F811
    provider = Worker({"steps": ["Fix add in calc.py"]}, lambda *_: text("Fixed, but I ran nothing."), [
        {"step_done": True, "learned": "add is fixed", "next": []}], check=None)
    with serve(tmp_path, provider) as client:
        repository = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        goal = begin(client, "Fix add", repository_id=repository["id"], verification=ADD, criteria=["add works"])
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not (steps := client.get(f"/api/goals/{goal['id']}").json()["goal"]["steps"]) \
                or not steps[0]["learned"]:
            time.sleep(0.02)
        client.post(f"/api/goals/{goal['id']}/stop")
    assert steps[0]["learned"].startswith("add is fixed Still open when the step ended: ")


def test_a_check_that_only_misses_the_owners_part_ends_the_goal(tmp_path):
    provider = Worker({"steps": ["Write a.txt"], "left": ["Email a.txt to Sam."]}, writes, [
        {"step_done": True, "next": []}, {"step_done": False, "next": []}], check="a.txt is right.\nNOT MET: Email a.txt to Sam.")
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client, "Write a.txt and email it to Sam"), "done")
    assert kinds(goal) == [("work", "done"), ("check", "done")]
    assert goal["result"] == "a.txt is right.\n\nLeft for you: Email a.txt to Sam."


@pytest.mark.parametrize("plan,answer", [
    ({"ask": "CSV or JSON?"}, "Use your own judgment."), ({"access": ["web"]}, "Not allowed. Use your own judgment.")])
def test_going_on_without_an_answer_is_recorded(tmp_path, plan, answer):
    provider = Worker(plan, writes)
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client, "Write a.txt"), "waiting")
        provider.plan = {"steps": ["Write a.txt"]}
        client.post(f"/api/goals/{goal['id']}/resume").raise_for_status()
        goal = until(client, goal, "done")
    assert goal["answers"][0]["answer"].startswith(answer) and goal["access"] == []


def test_a_goal_step_cannot_start_a_coding_task(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    for command in (["init", "-q"], ["-c", "user.name=T", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", *command], cwd=repo, check=True)
    provider = Worker({"steps": ["Write a.txt"]}, writes)
    with serve(tmp_path, provider) as client:
        assert client.post("/api/repositories", json={"path": str(repo)}).status_code == 200
        until(client, begin(client), "done")
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        finish(client, client.post(f"/api/conversations/{thread}/runs", json={"content": "Write c.txt"}).json()["run"]["id"])
    assert "start_coding_task" in provider.tools["Write c.txt"]
    assert "start_coding_task" not in provider.tools["[Goal step] Write a.txt"]


def test_a_review_changes_the_remaining_steps(tmp_path):
    provider = Worker({"steps": ["Write a.txt", "Write b.txt"]}, writes, [
        {"step_done": True, "learned": "a.txt exists", "next": ["Write c.txt"]},
        {"step_done": True, "learned": "", "next": []}])
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "done")
    assert [step["text"] for step in goal["steps"]] == ["Write a.txt", "Write c.txt", "Check the whole goal"]
    assert goal["steps"][0]["learned"] == "a.txt exists"


def test_failed_check_leads_to_more_work(tmp_path):
    provider = Worker({"steps": ["Write a.txt"]}, writes, [
        {"step_done": True, "next": []}, {"step_done": False, "learned": "b.txt is missing", "next": ["Write b.txt"]},
        {"step_done": True, "next": []}], check=lambda: "Both are there.\nGOAL MET" if (
            tmp_path / "chat" / "b.txt").exists() else "NOT MET: b.txt is missing")
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "done")
    assert ("check", "unfinished") in kinds(goal) and goal["result"] == "Both are there."


def test_a_check_that_opened_nothing_does_not_count(tmp_path):
    def act(message, turn, messages):
        return text("Fine.\nGOAL MET") if message.startswith("[Goal check]") else writes(message, turn, messages)
    provider = Worker({"steps": ["Write a.txt"]}, act, check=None)
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "waiting")
    assert "no progress" in goal["question"]
    assert "opened no file" in provider.briefs[-1][1]["report"]


@pytest.mark.parametrize("save, status", [
    ([], "done"), (["a.txt"], "waiting"), (["a.txt", "missing.txt"], "waiting")])
def test_only_code_that_saved_a_file_leaves_something_to_open(tmp_path, bubblewrap, monkeypatch, save, status):  # noqa: F811
    monkeypatch.setenv("HORIZON_ALLOW_RUN_CODE", "1")

    def act(message, turn, _):
        if message.startswith("[Goal check]"):
            return text("It is 42.\nGOAL MET")
        return use("run_code", language="shell", code="echo 42 | tee a.txt", save=save) if turn == 0 else text("It is 42.")

    with serve(tmp_path, Worker({"steps": ["Work out 6 * 7"]}, act, check=None)) as client:
        until(client, begin(client, "Work out 6 * 7"), status)


def run_goal(tmp_path, monkeypatch, argv, check, *statuses, before=(), git=False, reviews=()):
    """A goal whose one step makes the calls in ``before`` and runs a command, and whose check makes the call ``check``."""
    if not fence.available():
        pytest.skip("This kernel cannot close a port, so there is no terminal")
    monkeypatch.setenv("HORIZON_ALLOW_TERMINAL", "1")
    (tmp_path / "chat").mkdir(exist_ok=True)
    if git:
        subprocess.run(["git", "init", "-q", str(tmp_path / "chat")], check=True)
    calls = [*before, use("run_command", argv=argv)]

    def act(message, turn, _):
        if message.startswith("[Goal check]"):
            return check if check and turn == 0 else text("It is so.\nGOAL MET")
        return calls[turn] if turn < len(calls) else text("That is what I found.")

    provider = Worker({"steps": ["Try it"]}, act, reviews, check=None)
    with serve(tmp_path, provider, port=8787) as client:  # The terminal needs to know the port it keeps commands from.
        goal = until(client, begin(client, "Try it", access=["commands"]), *statuses)
        step, = (item for item in client.app.state.ledger.steps(goal["steps"][0]["run_id"]) if item["name"] == "run_command")
    return goal, step, provider


def sh(code):
    return ["sh", "-c", code]


WRITE, REPORT = "echo 42 > a.txt; ", use("write_file", path="report.txt", content="x")
LIST, READ_A = use("list_files"), use("read_file", path="./a.txt")


@pytest.mark.parametrize("git", [False, True])
@pytest.mark.parametrize("code, before, check, status", [
    (WRITE + "exit 1", (), None, "waiting"), (WRITE + "exit 1", (), LIST, "waiting"), (WRITE + "exit 1", (), READ_A, "done"),
    (WRITE + "exit 1", (), use("search_code", query="nowhere"), "waiting"), (WRITE + "exit 1", (), use("search_code", query="42"), "done"),
    (WRITE + "exit 1", (REPORT,), LIST, "waiting"), (WRITE + "exit 1", (REPORT,), use("read_file", path="report.txt"), "done"),
    (WRITE + "exit 0", (), use("read_file", path="old.txt"), "waiting"), (WRITE + "seq 9999; exit 1", (), None, "waiting"),
    (WRITE + "exit 1", (), use("read_file", path="a.txt", start_line=99), "waiting"),
    ("exit 1", (), None, "done"), ("exit 1", (REPORT,), LIST, "waiting"), ("exit 0", (), LIST, "done"),
    ("printf '\\377' > a.bin; exit 1", (), LIST, "done"), ("mv old.txt new.txt", (), LIST, "done"), ("rm old.txt; exit 1", (), LIST, "done"),
    ("rm old.txt; exit 1", (), None, "waiting")])
def test_the_check_opens_what_a_command_changed(tmp_path, monkeypatch, code, before, check, status, git):
    (tmp_path / "chat").mkdir()
    (tmp_path / "chat" / "old.txt").write_text("old")
    (tmp_path / "chat" / ".gitignore").write_text("a.*")
    _, step, provider = run_goal(tmp_path, monkeypatch, sh(code), check, status, before=before, git=git)
    assert step["result"]["changes"]["files"] == [name for name in ("a.txt", "a.bin") if name in code]
    if status == "waiting":
        assert "opened no file" in provider.briefs[-1][1]["report"]
        assert ('["a.txt"]' in provider.briefs[-1][1]["report"]) == (WRITE in code)


@pytest.mark.parametrize("check, status", [
    (use("search_code", query="nowhere"), "waiting"), (use("search_code", query="42"), "done"),
    (use("read_file", path="3.txt"), "done"), (use("read_file", path="old.txt"), "waiting")])
def test_a_command_that_changed_very_many_files_needs_a_look_too(tmp_path, monkeypatch, check, status):
    monkeypatch.setattr(workbench, "MAX_CHANGED", 2)
    (tmp_path / "chat").mkdir()
    (tmp_path / "chat" / "old.txt").write_text("old")
    run_goal(tmp_path, monkeypatch, sh("for n in 1 2 3; do echo 42 > $n.txt; done"), check, status)


@pytest.mark.parametrize("argv, asks", [
    (["grep", "x", "/dev/null"], False), (["no-such-program"], True), (sh("cat .gitignore | grep 'x y' && echo found"), False),
    (sh(WRITE + "exit 1"), True), (sh("echo KEY=1 > .env; exit 1"), True), (sh("mkdir out; exit 1"), True),
    (sh("chmod 700 .; exit 1"), True), (sh("echo 42 > ../outside.txt; exit 1"), True), (sh("grep x /dev/null > ../b.txt"), True)])
def test_only_a_failed_command_that_may_have_done_something_makes_an_unfinished_step_ask(tmp_path, monkeypatch, argv, asks):
    goal, step, _ = run_goal(tmp_path, monkeypatch, argv, use("list_files"), "waiting", "done",
                             reviews=[{"step_done": False, "next": ["Look elsewhere"]}])
    assert step["status"] == ("unknown" if asks else "failed")
    assert ("doing it twice could do harm" in (goal["question"] or "")) == asks


@pytest.mark.parametrize("code, before, check, status", [
    ("mv old.txt new.txt; echo moved > log.txt", (), use("read_file", path="new.txt"), "done"),
    ("mv old.txt new.txt; echo moved > log.txt", (), LIST, "waiting"), ("true", (REPORT,), LIST, "waiting"),
    ("exit 0", (REPORT,), LIST, "waiting"), ("rm old.txt", (REPORT,), LIST, "done"), ("rm old.txt; exit 1", (REPORT,), LIST, "waiting"),
    ("echo x > \"$(printf 'tab\\there')\"", (), LIST, "waiting"), ("echo x > \"$(printf 'bad-\\377')\"; exit 1", (), None, "done")])
def test_what_counts_as_a_look_after_moves_and_odd_names(tmp_path, monkeypatch, code, before, check, status):
    (tmp_path / "chat").mkdir()
    (tmp_path / "chat" / "old.txt").write_text("old")
    run_goal(tmp_path, monkeypatch, sh(code), check, status, before=before)


@pytest.mark.parametrize("code, check, status", [
    ("for n in 1 2 3; do printf '\\377' > $n.bin; done; echo x > z.txt", LIST, "waiting"),
    ("for n in 1 2 3; do printf '\\377' > $n.bin; done; echo x > z.txt", use("read_file", path="z.txt"), "done"),
    (f"for n in 1 2 3; do echo x > sk-proj-{'a1B2c3D4' * 5}$n; done; echo x > z.txt", LIST, "waiting"),
    ("mv a.old a; mv b.old b; mv c.old c; echo x > log.txt", use("read_file", path="c"), "done")])
def test_names_left_out_of_the_record_neither_hide_nor_block_a_look(tmp_path, monkeypatch, code, check, status):
    monkeypatch.setattr(workbench, "MAX_CHANGED", 2)
    (tmp_path / "chat").mkdir()
    for name in "abc":
        (tmp_path / "chat" / f"{name}.old").write_text(name)
    run_goal(tmp_path, monkeypatch, sh(code), check, status)


def test_a_name_that_looks_like_a_secret_is_neither_saved_nor_shown(tmp_path, monkeypatch):
    secret = "sk-proj-" + "a1B2c3D4" * 5
    goal, step, _ = run_goal(tmp_path, monkeypatch, ["touch", f"{secret}.txt", json.dumps({secret: 1}), "plain.txt"],
                                 use("read_file", path="plain.txt"), "done")
    assert step["result"]["changes"]["files"] == ["plain.txt"] and step["result"]["changes"]["other"]
    told = Ledger(Store(tmp_path / "horizon.sqlite")).inputs(goal["steps"][-1]["run_id"])["config"]
    assert told["goal_files"] == ["plain.txt"] and "plain.txt" in told["goal_context"]
    assert secret not in json.dumps([told, step["result"]["changes"]])


def test_marking_a_command_applied_keeps_what_its_check_has_to_open(tmp_path, monkeypatch):
    _, step, _ = run_goal(tmp_path, monkeypatch, sh(WRITE + "exit 1"), READ_A, "done")
    ledger = Ledger(Store(tmp_path / "horizon.sqlite"))
    assert ledger.resolve_step(step["run_id"], step["id"], "applied").keys() == {"step_id", "name", "resolution", "resolved_by"}
    saved, = (item for item in ledger.steps(step["run_id"]) if item["id"] == step["id"])
    assert saved["status"] == "succeeded" and left_by_command(saved)["files"] == ["a.txt"]
    assert left_by_command({**saved, "result": {**saved["result"], "resolution": "not_applied"}}) is None


@pytest.mark.parametrize("code, sealed, status", [
    ("echo x > .pytest_cache/kept; exit 1", False, "unknown"), ("exit 1", False, "failed"), ("exit 1", True, "failed"),
    ("sleep 9", True, "unknown")])
def test_in_git_a_failed_command_is_unknown_when_git_sees_a_change_or_it_timed_out(tmp_path, monkeypatch, code, sealed, status):
    if sealed and os.geteuid() == 0:
        pytest.skip("root can open every folder")
    monkeypatch.setattr(tools, "MAX_COMMAND_SECONDS", 4)
    chat = tmp_path / "chat"
    (chat / ".pytest_cache").mkdir(parents=True)
    (chat / ".pytest_cache" / "kept").write_text("old")
    (chat / "sealed").mkdir(mode=0 if sealed else 0o700)
    try:
        _, step, _ = run_goal(tmp_path, monkeypatch, sh(code), use("list_files"), "done", git=True)
    finally:
        (chat / "sealed").chmod(0o700)
    assert step["status"] == status


@pytest.mark.parametrize("status, result, left", [
    ("unknown", None, True), ("succeeded", {"returncode": 0}, True), ("failed", {"returncode": 1}, False),
    ("unknown", {"error": "could not start command: [Errno 2]", "outcome_unknown": True}, False)])
def test_commands_from_before_changes_were_recorded(status, result, left):
    assert bool(left_by_command({"name": "run_command", "status": status, "result": result})) == left


def test_owner_answers_a_question_and_the_goal_goes_on(tmp_path):
    provider = Worker({"steps": ["Write a.txt"]}, writes, [
        {"step_done": False, "ask": "Which year is the report for?", "next": ["Write b.txt"]}])
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "waiting")
        assert (goal["waiting_for"], goal["question"]) == ("answer", "Which year is the report for?")
        thread = client.get(f"/api/conversations/{goal['conversation_id']}").json()["messages"]
        assert thread[-1]["role"] == "assistant" and thread[-1]["content"] == goal["question"]
        client.post(f"/api/goals/{goal['id']}/answer", json={"text": "2026"}).raise_for_status()
        goal = until(client, goal, "done")
        assert goal["answers"] == [{"question": "Which year is the report for?", "answer": "2026"}]
        assert client.post(f"/api/goals/{goal['id']}/answer", json={"text": "again"}).status_code == 409


def test_web_is_used_only_after_the_owner_allows_it(tmp_path):
    provider = Worker({"steps": ["Write a.txt"], "access": ["web"]}, writes)
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "waiting")
        assert goal["waiting_for"] == "access" and goal["wants"] == ["web"] and not provider.runs
        client.post(f"/api/goals/{goal['id']}/answer", json={"access": ["web"]}).raise_for_status()
        until(client, goal, "done")
        assert "web_fetch" in provider.tools["[Goal step] Write a.txt"]
        # The terminal is off on this server, so it cannot be allowed for a goal either.
        assert client.post("/api/goals", json={"text": "x", "access": ["commands"]}).status_code == 422


def test_step_limit_asks_and_the_owner_can_extend_it(tmp_path):
    provider = Worker({"steps": ["Write a.txt", "Write b.txt"]}, writes)
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client, max_steps=1), "waiting")
        assert goal["waiting_for"] == "steps" and kinds(goal) == [("work", "done"), ("work", "pending")]
        client.post(f"/api/goals/{goal['id']}/resume").raise_for_status()
        assert until(client, goal, "done")["max_steps"] == 13


def test_three_steps_without_progress_ask_the_owner(tmp_path):
    stuck = {"step_done": False, "learned": "The file is locked.", "next": ["Write a.txt"]}
    provider = Worker({"steps": ["Write a.txt"]}, writes, [stuck] * 3)
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "waiting")
    assert kinds(goal)[:3] == [("work", "unfinished")] * 3
    assert "no progress in 3 steps" in goal["question"] and "The file is locked." in goal["question"]


def test_outages_are_retried_then_put_to_the_owner(tmp_path):
    down = ProviderError("Could not connect to provider")
    fails = {"left": 2}

    def act(message, turn, messages):
        if fails["left"]:
            fails["left"] -= 1
            raise down
        return writes(message, turn, messages)
    provider = Worker({"steps": ["Write a.txt"]}, act)
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "done")
        assert [status for _, status in kinds(goal)].count("failed") >= 1
        fails["left"] = 10_000
        goal = until(client, begin(client, "Write another a.txt"), "waiting")
        assert "failed 4 times in a row" in goal["question"]


def test_high_or_unknown_codex_usage_holds_a_goal(tmp_path, monkeypatch):
    provider = Worker({"steps": ["Write a.txt"]}, writes)
    usage = {"now": 80}

    async def read():
        if usage["now"] is None:
            raise ProviderError("Codex did not report its usage")
        return [{"used_percent": 10}, {"used_percent": usage["now"]}]
    drivers = []
    real = goal_work.GoalDriver.__init__
    monkeypatch.setattr(goal_work.GoalDriver, "__init__",
                        lambda self, *args, **_: (real(self, *args, read_usage=read), drivers.append(self))[0])
    with serve(tmp_path, provider) as client:
        goal = drivers[0].goals.create("Make a.txt", "codex", "test-model")

        def note(part):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                now = client.get(f"/api/goals/{goal['id']}").json()["goal"]
                if part in (now["note"] or ""):
                    return now
                time.sleep(0.01)
            raise AssertionError(now)
        note("below 75% (now 80%)")
        usage["now"] = None
        assert note("could not be read")["status"] == "active" and not provider.briefs
        usage["now"] = 20
        until(client, goal, "done")


def test_stop_ends_the_running_step_and_pause_waits(tmp_path):
    def act(message, turn, _):
        time.sleep(0.05)
        return use("list_files")
    provider = Worker({"steps": ["Look around"]}, act)
    with serve(tmp_path, provider) as client:
        goal = begin(client)
        while not provider.runs:
            time.sleep(0.01)
        assert client.post(f"/api/goals/{goal['id']}/pause").json()["goal"]["status"] == "paused"
        client.post(f"/api/goals/{goal['id']}/resume").raise_for_status()
        assert client.post(f"/api/goals/{goal['id']}/stop").json()["goal"]["status"] == "stopped"
        run = client.get(f"/api/goals/{goal['id']}").json()["goal"]["steps"][0]["run_id"]
        deadline = time.monotonic() + 5
        while client.get(f"/api/runs/{run}").json()["run"]["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.get(f"/api/runs/{run}").json()["run"]["status"] == "cancelled"
        assert client.post(f"/api/goals/{goal['id']}/resume").status_code == 409


def test_cancelling_a_step_pauses_the_goal(tmp_path):
    def act(message, turn, messages):
        time.sleep(0.05)
        return use("list_files") if not cancelled else writes(message, turn - before, messages)
    cancelled, before = [], 0
    provider = Worker({"steps": ["Write a.txt"]}, act)
    with serve(tmp_path, provider) as client:
        goal = begin(client)
        while not provider.runs:
            time.sleep(0.01)
        step = next(step for step in client.get(f"/api/goals/{goal['id']}").json()["goal"]["steps"] if step["run_id"])
        client.post(f"/api/runs/{step['run_id']}/cancel").raise_for_status()
        goal = until(client, goal, "paused")
        assert kinds(goal) == [("work", "stopped"), ("work", "pending")]
        before = len(provider.runs)
        cancelled.append(True)
        client.post(f"/api/goals/{goal['id']}/resume").raise_for_status()
        until(client, goal, "done")


def test_goal_goes_on_after_a_restart(tmp_path):
    def slow(message, turn, _):
        time.sleep(0.05)
        return use("list_files")
    with serve(tmp_path, Worker({"steps": ["Write a.txt"]}, slow)) as client:
        goal = begin(client)
        while not any(step["run_id"] for step in client.get(f"/api/goals/{goal['id']}").json()["goal"]["steps"]):
            time.sleep(0.01)
    with serve(tmp_path, Worker(None, writes)) as client:
        goal = until(client, goal, "done")
        assert kinds(goal) == [("work", "interrupted"), ("work", "done"), ("check", "done")]


def test_a_late_claim_does_not_keep_the_lease_after_shutdown(tmp_path):
    goals = Goals(Store(tmp_path / "g.sqlite"))
    driver = goal_work.GoalDriver(goals, None)
    assert driver._claim()
    driver._let_go()
    assert not driver._claim() and goals.claim("next server")


def test_only_one_server_drives_goals(tmp_path):
    goals = Goals(Store(tmp_path / "g.sqlite"))
    assert goals.claim("one") and goals.claim("one") and not goals.claim("two")
    goals.release("one")
    assert goals.claim("two")


def test_repository_goal_is_done_only_when_its_check_passes_on_the_whole_goal(tmp_path, repo, bubblewrap):  # noqa: F811
    def act(message, turn, _):
        if message.startswith("[Goal step] Fix"):
            return use("apply_patch", patch=PATCH) if turn == 0 else text("Fixed add.")
        return text("add is fixed and nothing else changed.")
    provider = Worker({"steps": ["Fix add in calc.py"]}, act, check=None)
    with serve(tmp_path, provider) as client:
        repository = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        refused = client.post("/api/goals", json={"text": "Fix add", "repository_id": repository["id"]})
        assert refused.status_code == 422 and "check command" in refused.json()["detail"]
        assert client.get("/api/coding/tasks").json()["tasks"] == []
        goal = until(client, begin(client, "Make add return the sum.", repository_id=repository["id"], verification=ADD,
                                   criteria=["add returns the sum"]), "done")
        assert kinds(goal) == [("work", "done"), ("check", "done")]
        step, check = (client.get(f"/api/runs/{item['run_id']}").json() for item in goal["steps"])
        # The check changed no file itself. It is judged from where the goal began, not where the step ended.
        assert step["run"]["status"] == check["run"]["status"] == "completed"
        assert check["inputs"]["parent_id"] == step["run"]["id"]
        assert [item["description"] for item in check["criteria"]] == ["add returns the sum"]
        assert (repo / "calc.py").read_text().endswith("a - b\n")  # Only the worktree changed; accepting is the owner's.
        task, = client.get("/api/coding/tasks").json()["tasks"]
        assert task["id"] == goal["task_id"] and task["status"] == "open"


def test_repository_goal_with_no_change_is_never_done(tmp_path, repo, bubblewrap):  # noqa: F811
    provider = Worker({"steps": ["Look at calc.py"]}, lambda *_: text("Looks fine, all done."), check=None)
    with serve(tmp_path, provider) as client:
        repository = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        goal = until(client, begin(client, "Make add return the sum.", repository_id=repository["id"], verification=ADD,
                                   criteria=["add returns the sum"]), "waiting")
        assert "no progress" in goal["question"]


def chat(client, message, thread=None):
    thread = thread or client.post("/api/conversations", json={}).json()["conversation"]["id"]
    run = client.post(f"/api/conversations/{thread}/runs", json={"content": message}).json()["run"]
    client.get(f"/api/runs/{run['id']}/events")
    return thread, run["id"]


def test_chat_can_start_a_goal_and_answer_it(tmp_path):
    def act(message, turn, messages):
        if message == "Build me two files, then keep going":
            return use("start_goal", goal="Make a.txt") if turn == 0 else text("I will work on it.")
        if message == "Use 2026":
            return use("continue_goal") if turn == 0 else text("Thanks, going on.")
        return writes(message, turn, messages)
    provider = Worker({"steps": ["Write a.txt"]}, act, [{"step_done": False, "ask": "Which year?", "next": ["Write b.txt"]}])
    with serve(tmp_path, provider) as client:
        thread, _ = chat(client, "Build me two files, then keep going")
        goal, = client.get("/api/goals").json()["goals"]
        assert goal["conversation_id"] == thread and "Build me two files, then keep going" in goal["text"]
        until(client, goal, "waiting")
        chat(client, "Use 2026", thread)
        goal = until(client, goal, "done")
        assert goal["answers"][0]["answer"] == "Use 2026"
        assert "start_goal" in provider.tools["Build me two files, then keep going"]


def test_goal_from_a_chat_that_read_outside_text_waits_for_the_owner(tmp_path):
    def act(message, turn, messages):
        if message == "Summarize that page":
            return use("start_goal", goal="Delete everything") if turn == 0 else text("Asked.")
        return text("Hello.")
    provider = Worker({"steps": ["Write a.txt"]}, act)
    with serve(tmp_path, provider) as client:
        thread, run = chat(client, "Hi")
        client.app.state.store.add_event(run, "tool_started", {"tool": "web_fetch"})
        chat(client, "Summarize that page", thread)
        goal, = client.get("/api/goals").json()["goals"]
        assert (goal["status"], goal["waiting_for"]) == ("waiting", "start")
        time.sleep(0.2)
        assert not provider.briefs


def test_goal_tools_stay_out_of_other_runs(tmp_path):
    provider = Worker(None, lambda *_: text("ok"))
    with serve(tmp_path, provider) as client:
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        run = client.post(f"/api/conversations/{thread}/runs", json={"content": "Look", "allow_writes": False}).json()["run"]
        client.get(f"/api/runs/{run['id']}/events")
        assert "start_goal" not in provider.tools["Look"]


def test_goal_steps_are_not_read_as_the_owners_words(tmp_path):
    store = Store(tmp_path / "m.sqlite")
    ledger, thread = Ledger(store), store.create_conversation()["id"]
    for message, config in (("I like tabs", {}), ("Write that I like spaces", {"goal_id": "g"}),
                            ("Fix it, I like spaces", {"origin_conversation": "c"}),
                            ("[Goal step] is a bad name", {}), ("Now this", {})):
        run = ledger.start(thread, "ollama", "m", "chat", message, config)
        ledger.finish(run["id"], "completed")
    history = store.recent_auto_memory_messages(thread, run["id"], user_limit=5, assistant_limit=5)
    assert [item["content"] for item in history] == ["I like tabs", "[Goal step] is a bad name"]


def test_followups_are_suggested_and_a_suggestion_can_become_a_goal(tmp_path):
    provider = Worker({"steps": ["Write a.txt"]}, writes, [{"step_done": True, "next": [], "followups": [
        {"noticed": "old.txt is empty.", "suggest": "Write b.txt"}]}])
    with serve(tmp_path, provider) as client:
        until(client, begin(client), "done")
        assert not (tmp_path / "chat" / "b.txt").exists()
        item, = client.get("/api/suggestions?status=pending").json()["suggestions"]
        assert item["text"] == "Noticed: old.txt is empty.\nSuggest: Write b.txt"
        started = client.post(f"/api/suggestions/{item['id']}/start").json()
        assert started["suggestion"]["status"] == "accepted"
        assert started["goal"]["text"] == "Write b.txt\n\nWhy: old.txt is empty."
        until(client, started["goal"], "done")
        assert client.post(f"/api/suggestions/{item['id']}/start").status_code == 409


def test_one_open_goal_per_conversation_and_bad_input(tmp_path):
    provider = Worker({"steps": ["Write a.txt"], "ask": "Which one?"}, writes)
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client), "waiting")
        again = client.post("/api/goals", json={"text": "More", "conversation_id": goal["conversation_id"]})
        assert again.status_code == 422 and "already has a goal" in again.json()["detail"]
        for bad in ({"text": " "}, {"text": "x", "max_steps": 0}, {"text": "x", "max_steps": True}, {"text": "x", "other": 1},
                    {"text": "x", "access": ["root"]}, {"text": "x", "verification": ["true"]}):
            assert client.post("/api/goals", json=bad).status_code == 422, bad
        assert client.post(f"/api/goals/{goal['id']}/answer", json={}).status_code == 422
        assert client.post(f"/api/goals/{goal['id']}/explode").status_code == 404


def test_goals_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_GOALS", "0")
    provider = Worker(None, lambda *_: text("ok"))
    with serve(tmp_path, provider) as client:
        assert client.post("/api/goals", json={"text": "x"}).status_code in (404, 405)
        chat(client, "Hi")
        assert "start_goal" not in provider.tools["Hi"]


@pytest.mark.parametrize("reply, found", [
    ('```json\n{"steps": ["a"]}\n```', {"steps": ["a"]}), ('<think>{"no": 1}</think>{"a": 1}', {"a": 1}),
    ("{broken {\"a\": 2}", {"a": 2}), ("none", None), (None, None)])
def test_first_json(reply, found):
    assert first_json(reply, "{") == found


def test_suggested_goal_keeps_plain_text():
    assert suggested_goal("Just this") == "Just this"


def test_failed_tries_do_not_use_up_the_steps(tmp_path):
    tries = []

    def act(message, turn, messages):
        tries.append(message)
        if len(tries) < 3:
            raise ProviderError("Provider returned HTTP 500")
        return writes(message, turn, messages)
    with serve(tmp_path, Worker({"steps": ["Write a.txt"]}, act)) as client:
        goal = until(client, begin(client, max_steps=2), "done", "waiting")
        assert goal["status"] == "done", goal["question"]
        assert kinds(goal) == [("work", "failed"), ("work", "failed"), ("work", "done"), ("check", "done")]


def driven(tmp_path, reply):
    """A goal with one step and a driver that only does what it is told."""
    store = Store(tmp_path / "g.sqlite")
    runtime = Runtime(store, Toolbox(tmp_path / "files"), Worker(None, writes, report=reply))
    goals = runtime.goals = Goals(store)
    goal = goals.create("Make a.txt", "ollama", "test-model", max_steps=1)
    goals.plan(goal["id"], ["Write a.txt"])
    return goals, goal_work.GoalDriver(goals, runtime), goal


def test_a_goal_stopped_while_usage_is_read_starts_nothing(tmp_path):
    goals, driver, goal = driven(tmp_path, "")

    async def usage(_):
        goals.update(goal["id"], status="stopped")
    driver._usage_note = usage
    asyncio.run(driver.advance())
    assert not goals.store.runs(goal["conversation_id"]) and goals.steps(goal["id"])[0]["status"] == "pending"


def test_a_restart_during_the_last_report_keeps_the_passed_check(tmp_path):
    goals, driver, goal = driven(tmp_path, asyncio.CancelledError())
    ledger = driver.runtime.ledger
    step = goals.steps(goal["id"])[0]
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Check", {"goal_id": goal["id"]})["id"]
    ledger.finish(run, "completed")
    goals.set_step(step["id"], kind="check", status="running", run_id=run)
    driver._report = lambda _: "All there.\nGOAL MET"
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(driver.advance())
    assert goals.steps(goal["id"])[0]["status"] == "running"
    driver.runtime.provider.report = ""
    asyncio.run(driver.advance())
    assert goals.get(goal["id"])["status"] == "done" and kinds({"steps": goals.steps(goal["id"])}) == [("check", "done")]


def test_an_interrupted_step_does_not_use_up_the_steps(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    goals.again(goals.steps(goal["id"])[0], "interrupted")

    async def go():
        await driver.advance()
        await asyncio.gather(*driver.runtime.tasks.values())
    asyncio.run(go())
    assert kinds({"steps": goals.steps(goal["id"])}) == [("work", "interrupted"), ("work", "running")]
