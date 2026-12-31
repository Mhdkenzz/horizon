"""A passing check completes a run only when it says something about the work that was done."""
import subprocess

import pytest
from fastapi.testclient import TestClient

from horizon.coding import ENV
from horizon.profiles import resolve_profile
from horizon.runtime_loop import _SAID_INCOMPLETE

from test_ade import ScriptedProvider, application, finish, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)
from test_stop_nudge import conversation_replies, criterion_of, last_tool, nudges

ADD = ["python3", "-c", "import calc; assert calc.add(2, 3) == 5"]
EDIT = dict(path="calc.py", before="return a + b", after="return b + a")


@pytest.fixture
def passing(repo, bubblewrap):  # noqa: F811
    """A repository whose approved check already passes, as when a feature has no test yet."""
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    subprocess.check_call(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@localhost",
                           "commit", "-qam", "works"], env=ENV)
    return repo


class Session:
    """One coding task whose runs follow each other in the same conversation."""

    def __init__(self, client, repo, provider):
        self.client, self.provider = client, provider
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        self.task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]["id"]
        self.thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]

    def run(self, respond, **payload):
        self.script(respond)
        response = self.client.post(f"/api/conversations/{self.thread}/runs", json={
            "content": "Add a feature.", "mode": "coding", "task_id": self.task, "verification": ADD,
            "criteria": ["Feature works"], **payload})
        assert response.status_code == 200, response.text
        return finish(self.client, response.json()["run"]["id"])

    def resume(self, run, respond):
        self.script(respond)
        response = self.client.post(f"/api/runs/{run}/resume", json={})
        assert response.status_code == 200, response.text
        return finish(self.client, response.json()["run"]["id"])

    def script(self, respond):
        self.provider.requests.clear()  # Turns count from 1 in every run.
        self.provider.respond = respond


@pytest.fixture
def session(tmp_path, passing):
    provider = ScriptedProvider(None)
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        yield Session(client, passing, provider)


def edit_then_stop(turn, *_):
    return use("replace_text", **EDIT) if turn == 1 else text("Done.")


def verify_and_link(first):
    """Verify and link the criterion from turn ``first`` on, then stop."""
    def respond(turn, messages, _):
        if turn == first:
            return use("run_verification", criteria=[criterion_of(messages)])
        if turn == first + 1:
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=last_tool(messages)["step_id"],
                       note="ok")
        return text("Done.")
    return respond


def warnings_of(detail):
    return {item["warning"] for item in detail["coverage"]["warnings"]}


def test_doing_nothing_is_not_complete_although_the_check_passes(session):
    detail = session.run(lambda *_: text("Done."))
    assert detail["run"]["status"] == "incomplete" and "No files have changed" in detail["run"]["error"]
    assert detail["criteria"][0]["status"] == "pending"
    assert "No files have changed" in nudges(session.provider)[0]
    reply = conversation_replies(session.client, detail["run"]["id"])[-1]
    assert "not marked complete" in reply and reply.endswith("Answer, not verified:\nDone.")


@pytest.mark.parametrize("criteria", [["Feature works"], [{"description": "Feature works", "check": ADD}]],
                         ids=["shared-check", "own-check"])
def test_the_model_cannot_verify_untouched_files_itself(session, criteria):
    detail = session.run(verify_and_link(1), criteria=criteria)
    assert detail["run"]["status"] == "incomplete" and "No files have changed" in detail["run"]["error"]
    refused = [step for step in detail["steps"] if step["name"] == "check_criterion"]
    assert "No files have changed" in refused[0]["result"]["error"]


def test_an_edit_that_was_undone_is_no_change(session):
    def respond(turn, messages, _):
        if turn == 1:
            return use("replace_text", **EDIT)
        if turn == 2:
            return use("replace_text", path=EDIT["path"], before=EDIT["after"], after=EDIT["before"])
        return verify_and_link(3)(turn, messages, _)

    detail = session.run(respond)
    assert detail["run"]["status"] == "incomplete" and "No files have changed" in detail["run"]["error"]


def test_harness_does_not_vouch_for_a_change_the_check_cannot_see(session):
    detail = session.run(edit_then_stop)
    assert detail["run"]["status"] == "incomplete" and "already passed before" in detail["run"]["error"]
    assert detail["criteria"][0]["status"] == "pending"
    assert "Answer, not verified:\nDone." in conversation_replies(session.client, detail["run"]["id"])[-1]


def test_model_confirms_the_change_with_the_step_the_nudge_names(session):
    def respond(turn, messages, _):
        if turn == 3:
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=nudged_step(session),
                       note="add() was changed")
        return edit_then_stop(turn)

    detail = session.run(respond)
    assert detail["run"]["status"] == "completed", detail["run"]
    assert detail["criteria"][0]["note"] == "add() was changed"
    assert "already_passing" in warnings_of(detail)
    [linked] = [step for step in detail["steps"] if step["name"] == "check_criterion"]
    assert "already passed before" in linked["result"]["warning"]


def test_small_model_nudge_asks_what_the_already_green_check_covers(session):
    session.provider.profile = resolve_profile("ollama", "local:4b")

    def respond(turn, *_):
        if turn == 3:
            return text("Incomplete: the requested feature is not covered by the current check.")
        return edit_then_stop(turn)

    detail = session.run(respond)
    [nudge] = nudges(session.provider)
    assert "full request" in nudge and "what the check actually exercises" in nudge
    assert detail["run"]["status"] == "incomplete" and len(session.provider.requests) == 3
    assert "feature is not covered" in detail["run"]["error"]


def test_small_model_saying_incomplete_early_is_sent_back_to_finish(session):
    session.provider.profile = resolve_profile("ollama", "local:4b")

    def respond(turn, messages, tools):
        if turn == 1:
            return text("Incomplete: add() has not been edited yet.")
        if turn == 2:
            return use("replace_text", **EDIT)
        return verify_and_link(3)(turn, messages, tools)

    detail = session.run(respond)
    assert len(nudges(session.provider)) == 1
    assert detail["run"]["status"] == "completed" and len(session.provider.requests) == 5


def test_an_older_step_is_refused_with_the_id_of_the_newest(session):
    """The harness verifies again on a stop, so the step the model remembers is no longer the newest."""
    session.provider.profile = resolve_profile("ollama", "local:4b")
    own = []

    def respond(turn, messages, tools):
        if turn == 1:
            return use("replace_text", **EDIT)
        if turn == 2:
            return use("run_verification", criteria=[criterion_of(messages)])
        if turn == 3:
            own.append(last_tool(messages)["step_id"])
        if turn == 4:
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=own[0], note="add() was changed")
        if turn == 5:
            newest = last_tool(messages)["error"].split("step_id ", 1)[1]
            assert newest != own[0]
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=newest, note="add() was changed")
        return text("Done.")

    detail = session.run(respond)
    assert detail["run"]["status"] == "completed" and len(session.provider.requests) == 6


@pytest.mark.parametrize("reply, incomplete", [
    ("Incomplete: no tests.", True), ("**Incomplete**: no tests.", True), ("The work is incomplete: no tests.", True),
    ("This task is not complete. No tests.", True), ("The parser was incomplete: I finished it.", False),
    ("The work is complete: incomplete rows are skipped.", False), ("Incomplete rows are now skipped.", False),
    ("Incomplete, skipped or failed checks: 0", False), ("**Incomplete, skipped, or failed checks:** 0. All pass.", False),
    ("Incomplete, failed tests: none\n\nAll done.", False), ("Incomplete: nothing.", False), ("Not done: 0", False),
    ("Incomplete, skipped or failed checks: 2", True), ("Incomplete, skipped or failed checks: 0 of 3 ran", True),
    ("Incomplete: none of the tests pass.", True), ("Incomplete: 0, but the docs are missing.", True), ("Incomplete: 0.5 is wrong.", True),
    ("Incomplete, docs are missing. Failed checks: 0", True), ("Incomplete, docs are missing, failed checks: 0", True),
    ("Incomplete, no tests were added.", True), ("Incomplete: None.\nSkipped: the Android check.", True)])
def test_only_an_opening_statement_that_the_work_is_incomplete_counts(reply, incomplete):
    assert bool(_SAID_INCOMPLETE.match(reply)) is incomplete


@pytest.mark.parametrize("tool_calls", [3, 10], ids=["budget-summary", "ordinary-stop"])
def test_small_model_can_report_incomplete_even_after_linking_a_pass(session, tool_calls):
    session.provider.profile = resolve_profile("ollama", "local:4b")

    def respond(turn, messages, tools):
        if turn == 1:
            return edit_then_stop(turn)
        if turn < 4:
            return verify_and_link(2)(turn, messages, tools)
        return text("The work is incomplete: one requested behavior is still missing.")

    detail = session.run(respond, budgets={"tool_calls": tool_calls})
    assert detail["criteria"][0]["status"] == "verified"
    assert detail["run"]["status"] == "incomplete"
    assert "one requested behavior is still missing" in detail["run"]["error"]
    assert len(session.provider.requests) == 4


def test_a_count_of_nothing_left_does_not_fail_a_verified_run(session):
    def respond(turn, messages, tools):
        return edit_then_stop(turn) if turn == 1 else verify_and_link(2)(turn, messages, tools) if turn < 4 else text(
            "Incomplete, skipped or failed checks: 0")
    detail = session.run(respond)
    assert detail["criteria"][0]["status"] == "verified" and detail["run"]["status"] == "completed", detail["run"]


def test_criterion_with_its_own_check_is_recorded_after_a_change(session):
    detail = session.run(edit_then_stop, criteria=[{"description": "add() keeps working", "check": ADD}])
    assert detail["run"]["status"] == "completed", detail["run"]
    assert "already_passing" in warnings_of(detail)


@pytest.mark.parametrize("limits", [{"allow_writes": False}, {"tools_allow": ["read_file", "run_verification"]}],
                         ids=["read-only", "no-edit-tools"])
def test_run_that_may_not_edit_is_not_asked_for_changes(session, limits):
    runtime = session.client.app.state.runtime
    start = runtime.start
    runtime.start = lambda *args, config=None, **kw: start(*args, config={**(config or {}), **limits}, **kw)
    detail = session.run(lambda *_: text("The check passes."))
    assert detail["run"]["status"] == "completed", detail["run"]


def test_resumed_run_counts_the_changes_made_before_it_stopped(session):
    first = session.run(edit_then_stop)
    assert first["run"]["status"] == "incomplete"
    detail = session.resume(first["run"]["id"], verify_and_link(1))
    assert detail["run"]["status"] == "completed", detail["run"]


def test_follow_up_with_a_new_goal_needs_its_own_change(session):
    def respond(turn, messages, _):
        return edit_then_stop(turn) if turn == 1 else verify_and_link(2)(turn, messages, _)

    first = session.run(respond)
    assert first["run"]["status"] == "completed", first["run"]
    detail = session.run(lambda *_: text("Done."), content="Now add another feature.", parent_id=first["run"]["id"])
    assert detail["run"]["status"] == "incomplete" and "No files have changed" in detail["run"]["error"]
    # The check ran on the first run's uncommitted edit, so its pass is known although no fact was saved.
    [baseline] = session.client.app.state.store.events(detail["run"]["id"], kind="workspace_baseline")
    assert baseline["data"]["passing"] == [ADD]


def test_resumed_run_from_before_baselines_were_recorded_is_not_refused(session):
    first = session.run(edit_then_stop)
    session.client.app.state.store._transaction(
        lambda conn: conn.execute("DELETE FROM events WHERE kind='workspace_baseline'"))
    detail = session.resume(first["run"]["id"], lambda *_: text("Done."))
    assert detail["run"]["status"] == "completed", detail["run"]


def test_budget_end_keeps_an_answer_the_check_cannot_prove(session):
    detail = session.run(edit_then_stop, budgets={"tool_calls": 1})
    assert detail["run"]["status"] == "incomplete" and "already passed before" in detail["run"]["error"]
    assert "Answer, not verified:\nDone." in conversation_replies(session.client, detail["run"]["id"])[-1]


def test_a_pass_from_before_the_edit_is_reported_as_outdated(session):
    def respond(turn, messages, _):
        if turn == 1:
            return use("run_verification", criteria=[criterion_of(messages)])
        if turn == 2:
            respond.step = last_tool(messages)["step_id"]
            return use("replace_text", **EDIT)
        if turn == 3:
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=respond.step, note="ok")
        return text("Done.")

    detail = session.run(respond)
    [linked] = [step for step in detail["steps"] if step["name"] == "check_criterion"]
    assert "changed after this verification" in linked["result"]["error"]


def nudged_step(session):
    return nudges(session.provider)[0].split("step_id for check_criterion is ", 1)[1].split(",", 1)[0]


def test_confirming_finished_work_does_not_need_spare_tool_budget(session):
    """The last budgeted call was the check Codex chose to repeat; it must still be able to confirm."""
    def respond(turn, messages, _):
        if turn == 3:
            return use("run_verification", criteria=[criterion_of(messages)])
        if turn == 4:
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=last_tool(messages)["step_id"],
                       note="add() was changed")
        return edit_then_stop(turn)

    detail = session.run(respond, budgets={"tool_calls": 2})
    assert detail["run"]["status"] == "completed", detail["run"]
    assert "Call run_verification again only if you edit" in nudges(session.provider)[0]


def test_spare_calls_only_confirm_and_still_end(session):
    def respond(turn, messages, _):
        return edit_then_stop(turn) if turn < 3 else use("read_file", path="calc.py")

    detail = session.run(respond, budgets={"tool_calls": 2, "model_turns": 30})
    reads = [step for step in detail["steps"] if step["name"] == "read_file"]
    assert detail["run"]["status"] == "incomplete" and len(reads) == 1  # The second budgeted call; the rest are refused.
    assert len(session.provider.requests) < 10


def test_spare_calls_run_out(session):
    def respond(turn, messages, _):
        return edit_then_stop(turn) if turn < 3 else use("run_verification", criteria=[criterion_of(messages)])

    detail = session.run(respond, budgets={"tool_calls": 2})
    own = [step for step in detail["steps"] if step["name"] == "run_verification" and not step["input"].get("harness")]
    assert detail["run"]["status"] == "incomplete" and len(own) == 3  # Two spare calls, then the last budgeted one.


def test_nudge_still_asks_for_a_check_that_has_not_run(session):
    other = ["python3", "-c", "import calc"]
    session.run(edit_then_stop, criteria=["Feature works", "Docs match", {"description": "Imports", "check": other}])
    nudge = nudges(session.provider)[0]
    assert "step_id for check_criterion is" in nudge and "call run_verification once for each group" in nudge
