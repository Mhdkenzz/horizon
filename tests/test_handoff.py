"""A chat starts code work in a registered repository by itself, and the result comes back to that chat."""
import json
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from horizon.coding import Workspaces
from horizon.handoff import START_CODING
from horizon.ledger import DEFAULT_BUDGETS
from horizon.runtime import Runtime

from test_ade import PATCH, ScriptedProvider, application, finish, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)
from test_autonomy import with_tests


def names(tools):
    return {item["function"]["name"] for item in tools or []}


def is_coding(tools):
    return "apply_patch" in names(tools)


class Models:
    """Answers the chat and the coding run separately, since both run at the same time."""

    def __init__(self, chat, coding=None):
        self.chat, self.coding, self.turns, self.tools = chat, coding or self.fix, {"chat": 0, "coding": 0}, {}

    @staticmethod
    def fix(turn, _):
        return use("apply_patch", patch=PATCH) if turn == 1 else text("Fixed add.")

    def __call__(self, _, messages, tools):
        if tools is None:  # Criteria drafting and reviews.
            return text("[]")
        kind = "coding" if is_coding(tools) else "chat"
        self.turns[kind] += 1
        self.tools.setdefault(kind, names(tools))
        return getattr(self, kind)(self.turns[kind], messages)


def begin(repository="repo", task="Fix add in calc.py so that it adds."):
    return lambda turn, messages: (use(START_CODING, repository=repository, task=task) if turn == 1
                                   else text("I started the fix. It will report here."))


def talk(client, repo=None, thread=None, **payload):
    if repo is not None:
        client.post("/api/repositories", json={"path": str(repo)})
    thread = thread or client.post("/api/conversations", json={}).json()["conversation"]["id"]
    response = client.post(f"/api/conversations/{thread}/runs", json={"content": "Fix add in my repo.", **payload})
    assert response.status_code == 200, response.text
    return thread, finish(client, response.json()["run"]["id"])


def started(app, detail):
    return [event["data"] for event in app.state.ledger.store.events(detail["run"]["id"], kind="coding_task_started")]


def shown(client, thread):
    return [item["content"] for item in client.get(f"/api/conversations/{thread}").json()["messages"]
            if item["role"] == "assistant"]


def wait_for_report(client, thread, count):
    deadline = time.monotonic() + 20
    while len(replies := shown(client, thread)) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    return replies


def test_a_chat_starts_the_work_and_gets_the_result(tmp_path, repo, bubblewrap):  # noqa: F811
    models = Models(begin())
    app = application(tmp_path, ScriptedProvider(models))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        thread, detail = talk(client, with_tests(repo))
        work = started(app, detail)[0]
        coding = finish(client, work["run_id"])
        replies = wait_for_report(client, thread, 2)
        conversation = client.get(f"/api/conversations/{work['conversation_id']}").json()["conversation"]
    assert detail["run"]["status"] == "completed" and coding["run"]["status"] == "completed"
    assert coding["run"]["mode"] == "coding" and coding["inputs"]["goal"] == "Fix add in calc.py so that it adds."
    assert coding["inputs"]["config"]["budgets"]["tool_calls"] == DEFAULT_BUDGETS["tool_calls"]
    assert conversation["mode"] == "coding" and work["conversation_id"] != thread
    assert replies[0] == "I started the fix. It will report here."
    assert "The code work in repo is done and its checks passed." in replies[1] and "Fixed add." in replies[1]
    assert f"horizon code review {work['task_id']}" in replies[1]
    assert (repo / "calc.py").read_text().endswith("a - b\n")  # The owner has accepted nothing yet.


def test_unfinished_work_is_reported_with_its_reason(tmp_path, repo, bubblewrap):  # noqa: F811
    models = Models(begin(), lambda *_: text("I could not find the bug."))
    app = application(tmp_path, ScriptedProvider(models))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        thread, detail = talk(client, with_tests(repo))
        coding = finish(client, started(app, detail)[0]["run_id"])
        report = wait_for_report(client, thread, 2)[1]
    assert coding["run"]["status"] == "incomplete"
    assert report.startswith("The code work in repo is not finished, and nothing reached the repository.")
    assert report.count("This run is not") == 1


@pytest.mark.parametrize("payload", [{"allow_writes": False}, {"tools_allow": ["read_file", "write_file"]}])
def test_restricted_chats_do_not_get_the_tool(tmp_path, repo, payload):
    models = Models(lambda *_: text("Here is what I found."))
    app = application(tmp_path, ScriptedProvider(models))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        talk(client, repo, **payload)
    assert START_CODING not in models.tools["chat"]


def test_agent_profiles_and_chats_without_repositories_do_not_get_the_tool(tmp_path, repo):
    models = Models(lambda *_: text("Here is what I found."))
    app = application(tmp_path, ScriptedProvider(models))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        talk(client)
        assert START_CODING not in models.tools.pop("chat")
        client.put("/api/agents/helper", json={"instructions": "Help."})
        talk(client, repo, agent="helper")
        assert START_CODING not in models.tools.pop("chat")
        talk(client)
        assert START_CODING in models.tools["chat"]


def test_a_goal_step_does_not_get_the_tool(tmp_path, repo):
    app = application(tmp_path, ScriptedProvider(Models(lambda *_: text("Hello."))))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _, detail = talk(client, repo)
        runtime = Runtime(app.state.ledger.store, None, ScriptedProvider(None),
                          workspaces=Workspaces(app.state.ledger.store, tmp_path / "worktrees"))
        assert runtime._handoff_schema(detail["run"]["id"], True, {})
        assert runtime._handoff_schema(detail["run"]["id"], True, {"goal_id": "g"}) is None


def test_a_chat_that_used_the_web_starts_work_without_web_access(tmp_path, repo):
    models = Models(begin(), lambda *_: text("Looked at it."))
    app = application(tmp_path, ScriptedProvider(models))
    store = app.state.ledger.store
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _, clean = talk(client, repo)
        finish(client, started(app, clean)[0]["run_id"])
        assert "web_fetch" in models.tools["coding"]
        models.turns, models.tools = {"chat": 0, "coding": 0}, {}
        thread, _ = talk(client, content="hello", allow_writes=False)
        store.add_event(store.latest_run(thread)["id"], "tool_started", {"tool": "web_fetch"})
        models.turns["chat"] = 0
        _, tainted = talk(client, thread=thread)
        coding = finish(client, started(app, tainted)[0]["run_id"])
    assert coding["inputs"]["config"]["allow_web"] is False and "web_fetch" not in models.tools["coding"]


def test_bad_requests_start_nothing(tmp_path, repo):
    def chat(turn, messages):
        if turn == 1:
            return use(START_CODING, repository="elsewhere", task="Fix it.")
        if turn == 2:
            return use(START_CODING, repository="repo", task="  ")
        return text(json.dumps([json.loads(item["content"]).get("error") for item in messages if item["role"] == "tool"]))

    app = application(tmp_path, ScriptedProvider(Models(chat)))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        thread, detail = talk(client, repo)
        assert client.get("/api/coding/tasks").json()["tasks"] == []
        assert all(json.loads(shown(client, thread)[-1]))
    assert started(app, detail) == []


def test_one_reply_starts_at_most_two_tasks(tmp_path, repo):
    def chat(turn, messages):
        return use(START_CODING, repository="repo", task=f"Task {turn}") if turn <= 3 else text("Started.")

    app = application(tmp_path, ScriptedProvider(Models(chat, lambda *_: text("Looked."))))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _, detail = talk(client, repo)
        for work in started(app, detail):
            finish(client, work["run_id"])
    assert len(started(app, detail)) == 2


def test_a_failed_start_leaves_no_open_task(tmp_path, repo, monkeypatch):
    start = Runtime.start

    def refuse(self, *args, **kwargs):
        if kwargs.get("mode") == "coding":
            raise ValueError("No provider")
        return start(self, *args, **kwargs)

    monkeypatch.setattr(Runtime, "start", refuse)
    app = application(tmp_path, ScriptedProvider(Models(begin())))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _, detail = talk(client, repo)
        tasks = client.get("/api/coding/tasks").json()["tasks"]
    assert started(app, detail) == [] and [item["status"] for item in tasks] == ["discarded"]


def test_two_repositories_with_one_name_are_told_apart(tmp_path, repo):
    other = tmp_path / "other" / "repo"
    subprocess.run(["git", "clone", "-q", str(repo), str(other)], check=True)
    seen = {}

    def respond(_, messages, tools):
        tool = next((item for item in tools or [] if item["function"]["name"] == START_CODING), None)
        seen["names"] = tool["function"]["parameters"]["properties"]["repository"]["enum"]
        return text("Hello.")

    app = application(tmp_path, ScriptedProvider(respond))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.post("/api/repositories", json={"path": str(other)})
        talk(client, repo)
    assert seen["names"] == sorted([str(repo), str(other)])
