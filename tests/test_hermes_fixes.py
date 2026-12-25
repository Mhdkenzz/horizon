"""Regressions for the bugs Hermes found in the tool link, helpers, Codex adapter and evaluation."""

import asyncio
import errno
import socket
import threading
from types import SimpleNamespace

import pytest

from horizon import evaluation, toolbridge
from horizon.codex import Codex, _Session
from horizon.helpers import Helpers
from horizon.providers import ProviderError
from test_ade import bubblewrap  # noqa: F401  (fixture)
from test_evaluation import Registry


def test_toolbridge_half_closes_when_stdin_read_fails(monkeypatch):
    write_closed = threading.Event()

    def read_stdin(_fd, _count):
        raise OSError(errno.EBADF, "stdin is closed")

    def shutdown(how):
        assert how == socket.SHUT_WR
        write_closed.set()

    def recv(_count):
        assert write_closed.wait(1), "the peer is still waiting for EOF"
        return b""

    link = SimpleNamespace(connect=lambda _path: None, shutdown=shutdown, recv=recv)
    monkeypatch.setattr(toolbridge, "os", SimpleNamespace(read=read_stdin))
    monkeypatch.setattr(toolbridge, "socket", SimpleNamespace(socket=lambda *_: link, AF_UNIX=socket.AF_UNIX,
                                                                SOCK_STREAM=socket.SOCK_STREAM, SHUT_WR=socket.SHUT_WR))
    toolbridge.main("unused.sock")


@pytest.mark.parametrize(("allowed", "expected"), [
    (None, ["list_files", "read_file", "read_artifact"]),
    (["ask_helpers", "list_files", "write_file"], ["list_files"]),
    (["ask_helpers"], []),
])
def test_helper_tools_are_within_the_parent_allowlist(allowed, expected):
    helpers = Helpers()
    helpers.ledger = SimpleNamespace(steps=lambda _run_id: [])
    helpers._event = lambda *_: None
    settings = []

    async def answer(*_args, config, writable, **_kwargs):
        assert not writable
        assert config["allow_web"] is False
        settings.append(config["tools_allow"])
        return "answer"

    helpers._agent_loop = answer
    config = {} if allowed is None else {"tools_allow": allowed}
    asyncio.run(helpers._ask_helpers("run", "chat", {"questions": ["Look at the notes"]}, None, None, config))
    assert settings == [expected]


async def test_closing_codex_before_login_task_starts_releases_the_caller(monkeypatch):
    codex = Codex({})

    async def unexpected_spawn():
        pytest.fail("Login startup should have been cancelled before spawning Codex")

    monkeypatch.setattr(codex, "_spawn", unexpected_spawn)
    caller = asyncio.create_task(codex.start_login())
    await asyncio.sleep(0)  # start_login has created the worker, but the worker has not run yet.
    await codex.close()

    with pytest.raises(ProviderError, match="sign-in ended before returning a URL"):
        await asyncio.wait_for(caller, 0.2)


async def test_interrupted_codex_resume_releases_only_unanswered_calls():
    second_response = asyncio.Event()
    replies, requests = [], []

    class Server:
        closed = False

        def unsubscribe(self, thread_id):
            pass

        async def respond(self, ident, result):
            if ident == 2 and result["success"]:
                second_response.set()
                await asyncio.Future()
            replies.append((ident, result["success"]))

        async def request(self, method, params):
            requests.append(method)

    codex, server = Codex({}), Server()
    session = _Session("thread", "model", "", asyncio.Queue(), "", server=server, turn_id="turn",
                       pending=[{"id": 1}, {"id": 2}])
    ids = ["call_run_chat_0", "call_run_chat_1"]
    anchor = {"tool_calls": [{"id": ident} for ident in ids]}
    results = [{"role": "tool", "tool_call_id": ident, "content": "{}"} for ident in ids]
    advance = asyncio.create_task(codex._advance(server, session, results, "", anchor, ""))
    await asyncio.wait_for(second_response.wait(), 1)
    advance.cancel()
    with pytest.raises(asyncio.CancelledError):
        await advance
    codex._drop(session)
    await codex.close()

    assert replies == [(1, True), (2, False)]
    assert requests == ["turn/interrupt", "thread/unsubscribe"]


def _task(**changes):
    return {"name": "fixture", "files": {"value.txt": "0\n"}, "prompt": "Set the value to 1.",
            "verification": ["true"], "grade": ["python3", "-c", "print(0)"], "expect": 1, **changes}


async def test_grader_preserves_unicode_line_separators_inside_json(tmp_path, bubblewrap):  # noqa: F811
    expected = {"text": "one\u0085two\u2028three\u2029four"}
    code = f"import json; print(json.dumps({expected!r}, ensure_ascii=False))"
    task = _task(grade=["python3", "-c", code], expect=expected)

    grading, value, found = await evaluation._run_grader(task, tmp_path)

    assert grading["command_completed"] and grading["returncode"] == 0
    assert (found, value) == (True, expected)


async def test_completed_evaluation_leaves_no_runtime_heartbeat(tmp_path, bubblewrap):  # noqa: F811
    report = await evaluation.evaluate({"tasks": [_task()]}, ["ollama:idle"], registry=Registry(), workdir=tmp_path)

    assert report["summary"][0]["graded_attempts"] == 1
    heartbeat = evaluation.Runtime._renew_leases.__qualname__
    assert not [task for task in asyncio.all_tasks() if task.get_coro().__qualname__ == heartbeat]


async def test_suite_check_rejects_a_grade_that_could_not_launch(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    real_grade = evaluation._run_grader

    async def run_grader(task, directory):
        if (directory / "value.txt").read_text() == "0\n":
            return {"command_completed": False, "timed_out": False, "returncode": 1}, None, False
        return await real_grade(task, directory)

    monkeypatch.setattr(evaluation, "_run_grader", run_grader)
    task = _task(reference={"value.txt": "1\n"},
                 grade=["python3", "-c", "from pathlib import Path; print(Path('value.txt').read_text().strip())"])

    [result] = await evaluation.check_suite({"tasks": [task]}, workdir=tmp_path)

    assert not result["ok"] and result["problems"] == ["Grading did not run"]
