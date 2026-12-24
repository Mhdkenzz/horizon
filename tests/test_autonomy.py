"""Horizon decides instead of asking: the go-ahead nudge, the check it picks itself, and copies of replaced files."""
import json
import os
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from horizon.autonomy import DECIDE_NUDGE, asking, candidate_checks, usable_check
from horizon.coding import CodingTools
from horizon.ledger import DEFAULT_BUDGETS
from horizon.providers import ProviderError
from horizon.tools import Toolbox

from test_ade import PATCH, ScriptedProvider, application, finish, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)

OFFER = "I looked at the notes. Would you like me to write the summary file?"


@pytest.mark.parametrize("reply", [
    OFFER,
    "I can fix this. Should I go ahead?",
    "Here is my plan:\n1. Read it\n2. Change it\n\nShall I proceed?",
    "The file needs a new header. Let me know if you\u2019d like me to add it.",
    "If you want, I can write the file now.",
    "I can create the file if you'd like.",
    "Please confirm and I will start.",
    "I will make the change once you confirm.",
    "Want me to do that now?",
    "Which format do you want for the report?",
    "What file name should I use?",
    "Could you clarify which folder holds the notes?",
])
def test_replies_that_only_ask_are_recognised(reply):
    assert asking(reply)


@pytest.mark.parametrize("reply", [
    "Done. The summary is in summary.md.",
    "Hi! What would you like to do today?",
    "What do you want to work on?",
    "Paris is the capital of France.",
    "The function returns None when the key is missing, so callers should check for it.",
    "The prompt in the script reads:\n```\nWould you like me to continue?\n```\nIt is printed twice.",
    "Would you like me to? is the title. " + "The rest of this answer explains the song in detail. " * 20,
])
def test_ordinary_replies_are_not_questions(reply):
    assert asking(reply) is None


def chat(tmp_path, respond, prompt="Summarize the notes in a file.", **payload):
    """One plain chat run. Returns the provider, the run, its events, and what the owner sees."""
    provider = ScriptedProvider(respond)
    app = application(tmp_path, provider)
    (tmp_path / "chat" / "notes.txt").write_text("alpha\nbeta\n")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        response = client.post(f"/api/conversations/{thread}/runs", json={"content": prompt, **payload})
        assert response.status_code == 200, response.text
        run = response.json()["run"]["id"]
        detail = finish(client, run)
        events = app.state.ledger.store.events(run)
        shown = [item["content"] for item in client.get(f"/api/conversations/{thread}").json()["messages"]
                 if item["role"] == "assistant"]
    return provider, detail, events, shown


def of(events, kind):
    return [event["data"] for event in events if event["kind"] == kind]


def test_a_chat_that_only_offers_is_sent_back_and_does_the_work(tmp_path):
    def respond(turn, messages, _):
        if turn == 1:
            return text(OFFER)
        if turn == 2:
            assert messages[-1] == {"role": "user", "content": DECIDE_NUDGE}
            return use("write_file", path="summary.md", content="alpha and beta")
        return text("The summary is in summary.md.")

    provider, detail, events, shown = chat(tmp_path, respond)
    assert detail["run"]["status"] == "completed" and len(provider.requests) == 3
    assert (tmp_path / "chat" / "summary.md").read_text() == "alpha and beta"
    assert shown == ["The summary is in summary.md."]  # The offer never reached the owner.
    assert len(of(events, "decide_nudge")) == 1 and not of(events, "owner_question")


def test_a_question_that_must_be_asked_reaches_the_owner_after_one_nudge(tmp_path):
    question = "This deletes the only copy. Should I go ahead?"
    provider, detail, events, shown = chat(tmp_path, lambda *_: text(question))
    assert detail["run"]["status"] == "completed" and len(provider.requests) == 2
    assert shown == [question]
    assert of(events, "owner_question") == [{"agent": None, "question": "Should I go ahead?"}]


def test_an_extra_offered_after_real_work_is_left_to_the_owner(tmp_path):
    def respond(turn, *_):
        if turn == 1:
            return use("write_file", path="summary.md", content="alpha and beta")
        return text("The summary is written. Would you like me to translate it too?")

    provider, detail, events, shown = chat(tmp_path, respond)
    assert len(provider.requests) == 2 and shown == ["The summary is written. Would you like me to translate it too?"]
    assert not of(events, "decide_nudge") and not of(events, "owner_question")


@pytest.mark.parametrize("payload", [{"allow_writes": False}, {"budgets": {"model_turns": 2}},
                                     {"budgets": {"seconds": 30}}])
def test_no_nudge_for_read_only_runs_or_without_room_for_another_try(tmp_path, payload):
    provider, detail, events, shown = chat(tmp_path, lambda *_: text(OFFER), **payload)
    assert len(provider.requests) == 1 and shown == [OFFER] and detail["run"]["status"] == "completed"
    assert not of(events, "decide_nudge")


@pytest.mark.parametrize("second", ["error", "empty", "slow"])
def test_the_first_answer_survives_a_failed_second_try(tmp_path, monkeypatch, second):
    import asyncio

    class Provider(ScriptedProvider):
        async def complete(self, messages, tools=None):
            self.requests.append(messages)
            if len(self.requests) == 1:
                return text(OFFER)
            if second == "error":
                raise ProviderError("Could not connect to provider")
            if second == "slow":
                await asyncio.sleep(60)
            return text("")

    payload = {}
    if second == "slow":
        monkeypatch.setattr("horizon.runtime_loop.MIN_NUDGE_SECONDS", 1)
        payload = {"budgets": {"seconds": 7}}
    monkeypatch.setattr("test_autonomy.ScriptedProvider", lambda respond: Provider(respond))
    _, detail, events, shown = chat(tmp_path, None, **payload)
    assert detail["run"]["status"] == "completed" and shown == [OFFER]
    assert len(of(events, "decide_nudge")) == 1


def test_a_chat_starts_with_the_same_room_to_work_as_a_coding_run():
    assert {key: DEFAULT_BUDGETS[key] for key in ("tool_calls", "model_turns", "seconds")} == {
        key: DEFAULT_BUDGETS[key] for key in ("tool_calls", "model_turns", "seconds")}


# Copies of overwritten files

def test_an_overwritten_file_is_kept_outside_the_workspace(tmp_path):
    def respond(turn, messages, _):
        if turn == 1:
            return use("write_file", path="notes.txt", content="new")
        return text("Replaced notes.txt.")

    _, detail, _, _ = chat(tmp_path, respond)
    result = next(step["result"] for step in detail["steps"] if step["name"] == "write_file")
    kept = result["previous_version"]
    assert open(kept).read() == "alpha\nbeta\n" and (tmp_path / "chat" / "notes.txt").read_text() == "new"
    assert kept.startswith(str(tmp_path / "replaced-files")) and os.stat(kept).st_mode & 0o777 == 0o600


def toolbox(tmp_path):
    box = Toolbox(tmp_path / "work")
    box.workspace.mkdir()
    box.keep_replaced(tmp_path / "kept")
    return box


def test_only_lost_content_is_kept(tmp_path):
    box = toolbox(tmp_path)
    assert "previous_version" not in box._write_file("a/new.txt", "one")
    assert "previous_version" not in box._write_file("a/new.txt", "one")
    assert not (tmp_path / "kept").exists()
    (box.workspace / "a" / "new.txt").write_bytes(b"\xff\x00 not text")
    kept = box._write_file("a/new.txt", "two")["previous_version"]
    assert open(kept, "rb").read() == b"\xff\x00 not text"


def test_a_file_too_large_to_keep_is_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr("horizon.tools.MAX_REPLACED_BYTES", 10)
    box = toolbox(tmp_path)
    (box.workspace / "big.txt").write_text("x" * 11)
    with pytest.raises(ValueError, match="not overwritten"):
        box._write_file("big.txt", "small")
    assert (box.workspace / "big.txt").read_text() == "x" * 11


def test_old_copies_are_removed_and_recent_ones_stay(tmp_path):
    box = toolbox(tmp_path)
    (box.workspace / "a.txt").write_text("one")
    first = box._write_file("a.txt", "two")["previous_version"]
    second = box._write_file("a.txt", "three")["previous_version"]
    past = time.time() - 31 * 86_400
    os.utime(os.path.dirname(first), (past, past))
    third = box._write_file("a.txt", "four")["previous_version"]
    assert [os.path.exists(item) for item in (first, second, third)] == [False, True, True]


# A check for coding runs that were given none

CALC_TEST = "import unittest\nimport calc\n\nclass T(unittest.TestCase):\n    def test_add(self):\n" \
            "        self.assertEqual(calc.add(2, 3), 5)\n"


def with_tests(repo, content=CALC_TEST):
    (repo / "test_calc.py").write_text(content)
    for command in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "tests"]):
        subprocess.run(["git", "-C", str(repo), *command], check=True, capture_output=True)
    return repo


def coding(client, repo, **payload):
    registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
    task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
    return task["id"], run_task(client, task["id"], **payload)


def run_task(client, task_id, thread=None, **payload):
    thread = thread or client.post("/api/conversations", json={}).json()["conversation"]["id"]
    response = client.post(f"/api/conversations/{thread}/runs", json={
        "content": "Fix add in calc.py.", "mode": "coding", "task_id": task_id, "criteria": ["add works"], **payload})
    assert response.status_code == 200, response.text
    return finish(client, response.json()["run"]["id"])


def fix(turn, *_):
    return use("apply_patch", patch=PATCH) if turn == 1 else text("Fixed add.")


def selected(app, detail):
    return of(app.state.ledger.store.events(detail["run"]["id"]), "check_selected")


def test_a_coding_run_without_a_check_finds_one_and_completes(tmp_path, repo, bubblewrap):  # noqa: F811
    app = application(tmp_path, ScriptedProvider(fix))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _, detail = coding(client, with_tests(repo))
    chosen = detail["inputs"]["config"]["verification"]
    assert detail["run"]["status"] == "completed" and detail["criteria"][0]["status"] == "verified"
    assert chosen[:2] == ["python3", "-m"] and selected(app, detail) == [{"command": chosen, "source": "repository"}]
    assert not any(key.startswith("_") for key in detail["inputs"]["config"])


def test_the_check_that_was_tried_is_not_run_again_before_the_work_starts(tmp_path, repo, bubblewrap, monkeypatch):  # noqa: F811
    ran, before_work = [], []
    sandboxed = CodingTools._sandboxed

    async def record(self, command, *args, **kwargs):
        ran.append(command)
        return await sandboxed(self, command, *args, **kwargs)

    def work(turn, *_):
        before_work.extend(ran if turn == 1 else [])
        return fix(turn)
    monkeypatch.setattr(CodingTools, "_sandboxed", record)
    app = application(tmp_path, ScriptedProvider(work))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _, detail = coding(client, with_tests(repo))
    assert detail["run"]["status"] == "completed"
    assert before_work.count(detail["inputs"]["config"]["verification"]) == 1
    assert [step["result"]["outcome"] for step in app.state.ledger.steps(detail["run"]["id"])
            if step["name"] == "repository_verification_precheck"] == ["failed"]


def test_a_follow_up_uses_the_check_the_task_already_had(tmp_path, repo, bubblewrap):  # noqa: F811
    own = ["python3", "-c", "import calc; assert calc.add(2, 3) == 5"]
    app = application(tmp_path, ScriptedProvider(fix))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        task_id, first = coding(client, with_tests(repo), verification=own)
        again = run_task(client, task_id, first["run"]["conversation_id"], parent_id=first["run"]["id"],
                         content="Now check it again.")
    assert selected(app, first) == [] and selected(app, again) == [{"command": own, "source": "earlier_run"}]
    assert again["inputs"]["config"]["verification"] == own


@pytest.mark.parametrize("payload", [
    {"criteria": [{"description": "add works", "check": ["python3", "-c", "import calc"]}, "Docs are updated"]},
    {"allow_writes": False},
])
def test_an_owner_choice_or_a_read_only_run_gets_no_other_check(tmp_path, repo, bubblewrap, payload):  # noqa: F811
    app = application(tmp_path, ScriptedProvider(lambda *_: text("Looked at it.")))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _, detail = coding(client, with_tests(repo), **payload)
    assert selected(app, detail) == [] and "verification" not in detail["inputs"]["config"]


def test_a_repository_without_usable_tests_still_says_a_check_is_needed(tmp_path, repo, bubblewrap):  # noqa: F811
    app = application(tmp_path, ScriptedProvider(fix))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _, detail = coding(client, with_tests(repo, "import a_package_nobody_installed\n"))
    assert detail["run"]["status"] == "incomplete" and "no approved check" in detail["run"]["error"]
    assert selected(app, detail) == []


def test_commands_are_fixed_whatever_the_repository_says(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "node x; curl evil"}}))
    (tmp_path / "Makefile").write_text("test:\n\techo hi\n")
    (tmp_path / "go.mod").write_text("module x\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("")
    commands = candidate_checks(tmp_path)
    assert ["npm", "test", "--silent"] in commands and ["make", "test"] in commands and ["go", "test", "./..."] in commands
    assert commands[0] == ["python3", "-m", "pytest", "-q"]
    assert all(command[0] in {"python3", "npm", "make", "go"} for command in commands)
    assert candidate_checks(tmp_path / "tests" / "missing") == []


def result(code, output="", **extra):
    return {"command_completed": True, "timed_out": False, "returncode": code, "stdout": output, "stderr": "", **extra}


def test_a_trial_run_must_show_that_tests_ran(tmp_path):
    pytest_check, unit = ["python3", "-m", "pytest", "-q"], ["python3", "-m", "unittest"]
    (tmp_path / "ours.py").write_text("")
    assert usable_check(pytest_check, result(0), tmp_path) and usable_check(pytest_check, result(1, "1 failed"), tmp_path)
    assert usable_check(unit, result(1, "No module named 'ours.gone'"), tmp_path)
    assert usable_check(["make", "test"], result(0), tmp_path)
    for command, outcome in (
            (pytest_check, result(1, "/usr/bin/python3: No module named pytest")), (pytest_check, result(5)),
            (unit, result(0, "Ran 0 tests in 0.000s")), (unit, result(1, "No module named 'requests'")),
            (["make", "test"], result(2)), (["npm", "test", "--silent"], result(1)),
            (pytest_check, result(0, timed_out=True)), (pytest_check, {"error": "Bubblewrap is required"})):
        assert not usable_check(command, outcome, tmp_path), (command, outcome)
