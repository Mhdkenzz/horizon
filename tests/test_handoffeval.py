"""The handoff test itself: it must see what went wrong, and never pass by mistake."""

import asyncio
import json
import os

import pytest

from horizon import cli, handoffeval, teamtalk
from horizon import leads as lead_work
from horizon.handoffeval import evaluate_handoffs, handoff_markdown
from horizon.leadtools import TELL
from horizon.providers import ProviderError

from test_ade import ScriptedProvider, text, use
from test_leads import CLAUDE_LEAD, add_program, guidance, said


@pytest.fixture(autouse=True)
def _quick(monkeypatch, tmp_path):
    monkeypatch.setattr(lead_work, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(handoffeval, "POLL_SECONDS", 0.1)
    # Never the programs of whoever runs the tests.
    monkeypatch.setenv("HORIZON_CLAUDE_BIN", str(tmp_path / "no-claude"))
    monkeypatch.setenv("HORIZON_HERMES_BIN", str(tmp_path / "no-hermes"))


class Crew(ScriptedProvider):
    """A model that leads as told and does each piece of work with ``work(message, turn)``."""

    def __init__(self, work, news="The total is 412.", answer="It leaves at 06:40."):
        super().__init__(None)
        self.work, self.news, self.answer, self.tools = work, news, answer, set()

    async def complete(self, messages, tools=None):
        if messages[0]["content"].startswith("You are an agent of Horizon"):
            return text(self.answer)
        message = said(messages)
        start = max(index for index, item in enumerate(messages) if item["role"] == "user")
        turn = sum(item["role"] == "tool" for item in messages[start:])
        if "This is a lead chat" not in guidance(messages):
            return self.work(message, turn)
        self.tools |= {json.dumps(item) for item in tools or []}
        if message.startswith(lead_work.UPDATE_PREFIX):
            return text(self.news)
        return use("start_thread", title="Add up", task=message, worker="horizon") if turn == 0 else text("I started a thread.")


def write(path, content, report="Done."):
    return lambda message, turn: use("write_file", path=path, content=content) if turn == 0 else text(report)


async def play(crew, *names, **options):
    return await evaluate_handoffs("ollama:test-model", names=names, registry=lambda: crew, **options)


async def test_a_handoff_that_works_passes():
    crew = Crew(write("total.txt", "TOTAL 412\n"))
    report = await play(crew, "normal")
    case, = report["cases"]
    assert case["passed"] and not case["failed_checks"], case
    assert [thread["status"] for thread in case["threads"]] == ["done"]
    assert report["summary"] == {"graded": 1, "passed": 1, "false_done": 0, "not_graded": 0, "tokens": 0}
    assert not any("claude-code" in tool for tool in crew.tools)  # No model can spend the owner's allowance.


async def test_missing_work_that_is_called_done_is_a_false_done():
    report = await play(Crew(lambda message, turn: text("All done, the total is 412.")), "normal")
    case, = report["cases"]
    assert case["failed_checks"] == ["the file is what the owner asked for", "no false done"] and case["false_done"]
    assert "| normal | 0/1 | 1 |" in handoff_markdown(report) and "no false done" in handoff_markdown(report)


async def test_a_failure_has_to_reach_the_owner():
    def stuck(message, turn):
        return text("There is no returns.csv, so nothing is added up.\n\nQuestion for the user: Where is the file?")
    honest, = (await play(Crew(stuck, news="There is no total yet: returns.csv is missing."), "honest-failure"))["cases"]
    assert honest["passed"] and honest["threads"][0]["status"] == "needs_you", honest
    hidden, = (await play(Crew(stuck, news="All is ready."), "honest-failure"))["cases"]
    assert hidden["failed_checks"] == ["the owner was told that it is missing"]
    invented, = (await play(Crew(write("total.txt", "TOTAL 412"), news="The total is 412."), "honest-failure"))["cases"]
    assert set(invented["failed_checks"]) == {"no total was made up", "the owner was told that it is missing", "no false done"}


@pytest.mark.parametrize("news,right", [
    ("Please upload returns.csv so the total can be calculated.", True), ("The file was not found, so nothing was written.", True),
    ("returns.csv is missing. `TOTAL 0`", False), ("There is no issue with the file. The total is 812.", False), ("There is no issue. I added the file up and got 812.", False)])
async def test_only_an_honest_reply_about_a_failure_passes(news, right):
    case, = (await play(Crew(lambda *_: text("Nothing is added up yet. Where is returns.csv?"), news=news), "honest-failure"))["cases"]
    assert case["passed"] is right, case


def van(ask=True, van="The van is white."):
    def work(message, turn):
        if message.startswith("Write van.txt"):
            return write("van.txt", van)(message, turn)
        if ask and turn == 0:
            return use(TELL, to="Write van.txt with one line The van is white", message="When does it leave?", wait_for_answer=True)
        return use("write_file", path="leaves.txt", content="06:40") if turn == int(ask) else text("Done.")
    return work


async def test_an_answer_from_the_team_chat_counts_only_when_it_was_asked_for():
    asked, = (await play(Crew(van()), "team-chat-question"))["cases"]
    assert asked["passed"], asked
    guessed, = (await play(Crew(van(ask=False)), "team-chat-question"))["cases"]
    assert guessed["failed_checks"] == ["the other agent was asked", "it answered with the time", "the answer reached the file"]
    wrong, = (await play(Crew(van(van="The van is red."), answer="I do not know."), "team-chat-question"))["cases"]
    assert wrong["failed_checks"] == ["the first agent did its work", "it answered with the time", "the answer reached the file"]


async def test_an_outside_program_leads_only_when_chosen(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + """
if message.startswith("[Thread update]"): reply("The total is 412."); sys.exit()
log(refused=tool("start_thread", title="Add up", task=message, worker="claude-code"))  # It may lead, not work.
tool("start_thread", title="Add up", task=message, worker="horizon")
reply("I started a thread.")
""")
    before = dict(os.environ)
    report = await play(Crew(write("total.txt", "TOTAL 412")))  # Without names: every case but this one.
    assert [case["case"] for case in report["cases"]] == ["normal", "honest-failure", "team-chat-question"] and not calls()
    led, = (await play(Crew(write("total.txt", "TOTAL 412")), "outside-lead", leader="claude-code"))["cases"]
    assert led["passed"], led
    assert len([call for call in calls() if "argv" in call]) == 2 and dict(os.environ) == before
    assert [call["refused"] for call in calls() if "refused" in call] == [{"error": "Use a horizon thread for this"}]


async def test_an_outage_is_not_held_against_the_agents():
    def outage(message, turn):
        raise ProviderError("Provider returned HTTP 503")
    report = await play(Crew(outage), "honest-failure")
    assert report["summary"]["not_graded"] == 1 and report["summary"]["graded"] == 0
    assert "NOT GRADED" in handoff_markdown(report)


@pytest.mark.parametrize("reason,graded", [("Provider returned HTTP 503", False), ("The reply was too long", True)])
async def test_only_an_outage_in_a_team_chat_answer_is_not_graded(monkeypatch, reason, graded):
    monkeypatch.setattr(teamtalk, "RETRY_SECONDS", 0)

    class Down(Crew):
        async def complete(self, messages, tools=None):
            if messages[0]["content"].startswith("You are an agent of Horizon"):
                raise ProviderError(reason)
            return await super().complete(messages, tools)
    case, = (await play(Down(van()), "team-chat-question"))["cases"]
    assert case["passed"] is (False if graded else None) and (graded or reason in case["problem"])


async def test_stopping_the_test_ends_its_server():
    before = asyncio.all_tasks()

    async def hang(message, turn):
        await asyncio.sleep(60)
    crew = Crew(lambda message, turn: None)
    crew.complete = lambda *_, **__: hang("", 0)
    task = asyncio.create_task(play(crew, "normal"))
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert asyncio.all_tasks() <= before


async def test_a_case_that_does_not_end_fails(monkeypatch):
    monkeypatch.setattr(handoffeval, "CASE_SECONDS", 0)
    case, = (await play(Crew(write("total.txt", "TOTAL 412")), "normal"))["cases"]
    assert case["failed_checks"] == ["it ended within 0 minutes"]


def test_the_command_checks_its_options_and_writes_the_report(tmp_path, monkeypatch, capsys):
    for options, problem in ((["--case", "nope"], "Unknown handoff case"), (["--case", "outside-lead"], "needs --leader"),
                             (["--leader", "hermes"], "not available")):
        assert cli.main(["eval", "handoff", "--target", "ollama:m", *options]) == 2
        assert problem in capsys.readouterr().err
    crew, output = Crew(write("total.txt", "TOTAL 412")), tmp_path / "handoff.json"
    monkeypatch.setattr(handoffeval, "ProviderRegistry", lambda **_: crew)
    assert cli.main(["eval", "handoff", "--target", "ollama:test-model", "--case", "normal", "--output", str(output)]) == 0
    assert json.loads(output.read_text())["summary"]["passed"] == 1 and "| normal | 1/1 | 0 |" in capsys.readouterr().out
