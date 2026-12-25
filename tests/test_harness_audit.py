"""Faults that two audits of the harness found on 2026-12-24, each with the case that showed it."""
import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from horizon import cli, codexpatch, leads as lead_work, testcheck
from horizon.coding import CodingTools, Workspaces, _readonly_workspace_masks
from horizon.evaluation import compare, comparison_markdown
from horizon.ledger import Ledger
from horizon.memory import _grounding, store_auto_memories
from horizon.monitoring import AgentMonitor
from horizon.redaction import sanitize_text
from horizon.runtime import Runtime
from horizon.runtime_compression import RECEIPT_FIELDS, _bound_protocol_messages, _clip_tool_content
from horizon.runtime_tools import MAX_TOOL_OUTPUT_CHARS, _truncate_result
from horizon.store import Store
from horizon.textcalls import parse_text_tool_calls
from horizon.tools import Toolbox

from test_ade import PATCH, ScriptedProvider, application, finish, start, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)
from test_goals import Worker, begin, driven, kinds, serve, until
from test_goals import _quick  # noqa: F401  (fixture)
from test_leads import CLAUDE_DONE, Team, add_program, ended, open_lead, starter, tell
from test_monitoring import FakeClient, FakeResponse, _profile


def run_chat(tmp_path, respond, **payload):
    from fastapi.testclient import TestClient
    provider = ScriptedProvider(respond)
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        run = start(client, **payload)
        return provider, finish(client, run), client.get(f"/api/runs/{run}/events").text


def developer(messages):
    return "\n".join(str(item["content"]) for item in messages if item["role"] in ("system", "developer"))


# What the model is given

def test_a_long_answer_is_kept_whole(tmp_path):
    answer = "word " * 6_000
    _, detail, _ = run_chat(tmp_path, lambda *_: text(answer))
    assert detail["run"]["status"] == "completed" and detail["final_result"]["content"].strip() == answer.strip()


def test_the_model_is_told_the_date(tmp_path):
    provider, _, _ = run_chat(tmp_path, lambda *_: text())
    assert f"Today is {time.strftime('%A, %B')}" in developer(provider.requests[-1])


def test_a_chat_can_change_part_of_a_file(tmp_path):
    (tmp_path / "chat").mkdir()
    (tmp_path / "chat" / "plan.txt").write_text("one\ntwo\n")
    run_chat(tmp_path, lambda turn, *_: use("replace_text", path="plan.txt", before="two", after="three") if turn == 1 else text())
    assert (tmp_path / "chat" / "plan.txt").read_text() == "one\nthree\n"


def test_paging_through_a_large_result_misses_nothing(tmp_path):
    store = Store(tmp_path / "l.sqlite")
    ledger = Ledger(store)
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text()), auto_memory=False)
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "m", "chat", "g", {})["id"]
    whole = "".join(f'line {number} "quoted" \u00e9\n' for number in range(1_500))

    class Tools(Toolbox):
        async def execute(self, name, arguments):
            return {"content": whole}

    tools = Tools(tmp_path)

    async def read():
        first = await runtime._tool(run, "search_code", {"query": "a"}, conversation, None, tools)
        shown, offset = first["preview"], len(first["preview"])
        assert f"offset {offset}" in first["note"]
        while offset is not None:
            page = await runtime._tool(run, "read_artifact", {"step_id": first["step_id"], "offset": offset},
                                       conversation, None, tools)
            shown, offset = shown + page["text"], page["next_offset"]
        return shown
    assert asyncio.run(read()) == whole


def test_redaction_of_long_unbroken_text_is_fast():
    began = time.monotonic()
    sanitize_text("A" * 200_000)
    sanitize_text("a" * 200_000 + "://")
    assert time.monotonic() - began < 5


def test_a_shortened_result_stays_readable_and_keeps_its_receipt():
    content = json.dumps({"stdout": "x" * 9_000, "returncode": 1, "step_id": "step-1", "error": "It failed"})
    value = json.loads(_clip_tool_content({"role": "tool", "tool_call_id": "1", "content": content}, 700))
    assert (value["returncode"], value["step_id"], value["error"]) == (1, "step-1", "It failed")
    assert len(value["stdout"]) < 700 and {"returncode", "step_id", "error"} <= RECEIPT_FIELDS


def test_a_notice_does_not_replace_the_owners_request():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "Rename foo to bar everywhere"},
                *({"role": "assistant", "content": "filler " * 300} for _ in range(8)),
                {"role": "user", "notice": True, "content": "Criteria are not verified yet"}]
    bounded = _bound_protocol_messages(messages, 4_000)
    said = [item["content"] for item in bounded if item["role"] == "user"]
    assert "Rename foo to bar everywhere" in said and said[-1] == "Criteria are not verified yet"
    assert not any("notice" in item for item in bounded)


def test_a_broken_call_written_as_text_is_reported():
    rejected = []
    calls, _ = parse_text_tool_calls('<tool_call>{"name": "read_file", "arguments": {"path": </tool_call>',
                                     {"read_file": {"type": "object", "properties": {"path": {"type": "string"}}}},
                                     mutating_tools=set(), coding_run=False, rejected=rejected, denied=set())
    assert calls == [] and rejected


# Files

SCOPED = """class A:
    def run(self):
        return 1


class B:
    def run(self):
        return 2
"""


def patched(patch, before):
    changes = codexpatch.parse_patch(patch)
    return codexpatch.apply_changes(changes, before)


def test_a_patch_stays_in_the_class_it_names():
    patch = "*** Begin Patch\n*** Update File: m.py\n@@ class A:\n-        return 2\n+        return 3\n*** End Patch"
    with pytest.raises(ValueError):
        patched(patch, {"m.py": SCOPED})
    right = patch.replace("class A", "class B")
    assert patched(right, {"m.py": SCOPED})["m.py"].endswith("return 3\n")


def test_only_files_git_does_not_have_are_copied_before_an_edit(tmp_path, repo):
    (repo / "new.txt").write_text("notes\n")
    tools = CodingTools(repo, None)
    tools.keep_replaced(tmp_path / "kept")
    patch = ("*** Begin Patch\n*** Delete File: new.txt\n*** Update File: calc.py\n@@\n-    return a - b\n+    return a + b\n"
             "*** End Patch")
    assert asyncio.run(tools.execute("apply_patch", {"patch": patch}))["applied"]
    assert not (repo / "new.txt").exists()
    kept = [path for path in (tmp_path / "kept").rglob("*") if path.is_file()]
    assert [path.name for path in kept] == ["new.txt"] and kept[0].read_text() == "notes\n"


def test_an_edit_the_owner_took_back_is_not_silently_repeated(tmp_path):
    def respond(turn, *_):
        if turn in (1, 3, 4):
            return use("write_file", path="note.txt", content="once")
        return text("partial", finish_reason="length") if turn == 2 else text("finished")
    from fastapi.testclient import TestClient
    provider = ScriptedProvider(respond)
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        run = start(client)
        finish(client, run)
        (tmp_path / "chat" / "note.txt").write_text("mine")
        child = client.post(f"/api/runs/{run}/resume").json()["run"]["id"]
        finish(client, child)
        told = [item["content"] for item in provider.requests[3] if item["role"] == "tool"]
        assert "has changed since then" in told[-1]
        assert (tmp_path / "chat" / "note.txt").read_text() == "once"  # Asked for again after being told.


def test_links_are_not_masked_in_the_sandbox(tmp_path, bubblewrap):  # noqa: F811
    (tmp_path / "private").symlink_to(tmp_path.parent / "elsewhere")
    (tmp_path / "check.py").write_text("print('ran')")
    tools = CodingTools(tmp_path, ["/usr/bin/python3", "check.py"], 30)
    assert _readonly_workspace_masks(tmp_path, tools) == []
    assert asyncio.run(tools.execute("run_verification", {"criteria": []}))["returncode"] == 0


def test_a_fault_is_run_even_when_an_equally_large_compiled_file_exists(tmp_path, bubblewrap):  # noqa: F811
    source = tmp_path / "limit.py"
    source.write_text("LIMIT = 1\n")
    (tmp_path / "check.py").write_text("import limit; assert limit.LIMIT == 2")
    subprocess.run(["/usr/bin/python3", "-c", "import limit"], cwd=tmp_path, check=True)
    changed = tmp_path.parent / "changed.py"
    changed.write_text("LIMIT = 2\n")
    info = source.stat()
    os.utime(changed, ns=(info.st_atime_ns, info.st_mtime_ns))
    tools = CodingTools(tmp_path, ["/usr/bin/python3", "check.py"], 30)
    assert list((tmp_path / "__pycache__").iterdir())
    result = asyncio.run(tools._sandboxed(["/usr/bin/python3", "check.py"], 30, overlay=(changed, "limit.py")))
    assert result["returncode"] == 0, result


def test_tested_sources_follow_what_a_package_passes_on(tmp_path):
    for name, content in {"shop/__init__.py": "from .prices import total\nfrom .stock import count as left\n",
                          "shop/prices.py": "", "shop/stock.py": "", "tests/test_total.py": "from shop import total",
                          "tests/test_left.py": "from shop import left"}.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(content)
    assert testcheck.tested_sources(tmp_path, ["tests/test_total.py"]) == ["shop/prices.py", "shop/__init__.py"]
    assert testcheck.tested_sources(tmp_path, ["tests/test_left.py"]) == ["shop/stock.py", "shop/__init__.py"]


# Scores

def scores(tasks, **hashes):
    row = {"provider": "p", "model": "m", "graded_pass": 0, "graded_attempts": 1, "false_completions": 0, "median_seconds": 1,
           "by_task": {name: {"graded_pass": passed, "graded_attempts": graded} for name, (passed, graded) in tasks.items()}}
    return {"summary": [row], "task_hashes": hashes}


def test_compare_leaves_out_changed_and_ungraded_tasks():
    result = compare(scores({"a": (1, 2), "b": (0, 2), "c": (2, 2)}, a="1", b="1", c="1"),
                     scores({"a": (2, 2), "b": (2, 2), "c": (0, 0)}, a="1", b="2", c="1"))
    row = result["models"][0]
    assert (row["pass_rate_before"], row["pass_rate_after"], row["fixed"]) == (0.5, 1.0, ["a"])
    assert result["changed_tasks"] == ["b"] and row["ungraded"] == ["c"]
    assert "the task itself changed: b" in comparison_markdown(result)


# Memory

def test_every_number_in_a_memory_needs_the_users_own_words():
    said = "I prefer lines of 80 characters in Python code."
    assert _grounding("Prefers lines of 80 characters in Python code", None, said, (), kind="preference")[0]
    assert not _grounding("Prefers lines of 20 characters in Python code", None, said, (), kind="preference")[0]
    assert _grounding("Likes 2 reviewers per change", None, "I like two reviewers per change.", (), kind="preference")[0]


def test_an_older_message_does_not_replace_what_the_user_said_later(tmp_path):
    store = Store(tmp_path / "m.sqlite")
    ledger = Ledger(store)

    def message():
        conversation = store.create_conversation()["id"]
        return conversation, ledger.start(conversation, "ollama", "m", "chat", "g", {})["id"]

    def learn(item, said, conversation, run):
        return store_auto_memories(store, [{"kind": "preference", "scope": "user", "topic": "indentation-style", "text": item}],
                                   user_text=said, run_id=run, conversation_id=conversation)
    older = message()
    time.sleep(0.01)
    newer = message()
    assert learn("Prefers spaces over tabs", "I prefer spaces over tabs now.", *newer)
    assert learn("Prefers tabs over spaces", "I prefer tabs over spaces.", *older) == []
    assert [item["content"] for item in store.list_memories() if not item["superseded_by"]] == ["Prefers spaces over tabs"]


def test_a_memory_document_that_cannot_be_read_whole_is_not_overwritten(tmp_path):
    from fastapi.testclient import TestClient
    app = application(tmp_path, ScriptedProvider(lambda *_: text()))
    store = app.state.store
    memory = store.add_memory("Prefers tabs", scope="user", source="auto", kind="preference", key="topic:x")
    suggestion = store.add_suggestion("memory_md", "Prefers tabs", memory_id=memory["id"])
    path = Path(store.owner_root) / "MEMORY.md"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for content in (b"\xff\xfe not text", b"- line\n" * 400):
            path.write_bytes(content)
            assert client.post(f"/api/suggestions/{suggestion['id']}/accept").status_code == 409
            assert path.read_bytes() == content and store.suggestion(suggestion["id"])["status"] == "pending"
        path.unlink()
        assert client.post(f"/api/suggestions/{suggestion['id']}/accept").status_code == 200


def test_vectors_of_another_size_are_made_again_for_the_query(tmp_path):
    class Embedder:
        model, size = "m", 2

        def embed(self, texts):
            return [[1.0] * self.size for _ in texts]
    embedder = Embedder()
    Store(tmp_path / "e.sqlite", embedder=embedder).add_memory("User drives a car", scope="user")
    embedder.size = 3  # The model behind the same name changed while Horizon was off.
    assert Store(tmp_path / "e.sqlite", embedder=embedder).semantic_memories("vehicle")


# Work that goes on by itself

def test_a_cut_off_command_is_not_repeated_by_a_goal(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    ledger, step = driver.runtime.ledger, goals.steps(goal["id"])[0]
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Pay", {"goal_id": goal["id"]})["id"]
    arguments = driver.runtime._logged_arguments("run_command", {"argv": ["pay", "--now"]})
    ledger.begin_step(run, "tool", "run_command", None, arguments, mutates=True)
    ledger.finish(run, "interrupted")
    goals.set_step(step["id"], status="running", run_id=run)
    asyncio.run(driver.advance())
    now = goals.get(goal["id"])
    assert now["status"] == "waiting" and "`pay --now`" in now["question"]


def test_a_goal_with_something_open_is_not_called_done(tmp_path):
    provider = Worker({"steps": ["Write a.txt"], "left": ["Email a.txt to Sam."]},
                      lambda message, turn, _: use("write_file", path="a.txt", content="x") if turn == 0 else text("Wrote it."),
                      [{"step_done": True, "next": []}, {"step_done": False, "next": []}],
                      check="a.txt is short.\nNOT MET: a.txt lacks the prices.")
    with serve(tmp_path, provider) as client:
        goal = until(client, begin(client, "Write a.txt and email it to Sam"), "waiting")
    assert "still found this open: a.txt lacks the prices" in goal["question"]


def test_reading_a_working_thread_does_not_return_its_old_report(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "done")
        leads = client.app.state.runtime.leads
        run = client.app.state.store.latest_run(lead)["id"]
        assert leads.call("read_thread", run, lead, {"thread": 1})["report"] == "Report on: Do it"
        leads._write("UPDATE lead_threads SET status='working'")
        now = leads.call("read_thread", run, lead, {"thread": 1})
        assert "report" not in now and now["report_before_this_work"] == "Report on: Do it"
        leads._write("UPDATE lead_threads SET status='done'")


def test_a_read_only_message_is_kept_or_refused_in_lead_chats(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_DONE)
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        body = {"content": "Look only", "allow_writes": False}
        assert client.post(f"/api/conversations/{lead}/runs", json=body).status_code == 422
        tell(client, lead)
        thread = ended(client, lead, "done")
        run = client.post(f"/api/conversations/{thread['conversation_id']}/runs", json=body).json()["run"]["id"]
        assert finish(client, run)["inputs"]["config"]["allow_writes"] is False
        started = client.post(f"/api/conversations/{lead}/threads", json={"task": "Do it", "worker": lead_work.CLAUDE})
        assert started.status_code == 200, started.text
        outside = ended(client, lead, "done", 2)
        assert client.post(f"/api/conversations/{outside['conversation_id']}/runs", json=body).status_code == 422
        # A finished outside run can be rated like any other.
        latest = client.app.state.store.latest_run(outside["conversation_id"])["id"]
        assert client.app.state.store.get_episode_for_run(latest)


def test_a_workers_branch_is_not_moved(tmp_path, repo):
    store = Store(tmp_path / "w.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text()), workspaces=workspaces)
    task = workspaces.create(workspaces.register(repo)["id"])
    folder = Path(task["path"])

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=folder, check=True,
                              capture_output=True, text=True).stdout.strip()
    git("switch", "-q", "-c", "work")
    (folder / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git("commit", "-qam", "Fix")
    tip = git("rev-parse", "work")

    async def no_check(run_id, task, config):
        return {}
    runtime._choose_check = no_check
    asyncio.run(runtime._check_external("run", task, {}))
    assert git("rev-parse", "work") == tip and git("rev-parse", "HEAD") == task["base"]
    assert workspaces.changes(task)


def test_a_cancelled_start_leaves_no_worktree_open(tmp_path, repo):
    store = Store(tmp_path / "h.sqlite")
    ledger = Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text()), workspaces=workspaces)
    workspaces.register(repo)
    run = ledger.start(store.create_conversation()["id"], "ollama", "m", "chat", "g", {})["id"]
    real = workspaces.create

    def slow(ident):
        time.sleep(0.2)
        return real(ident)
    workspaces.create = slow

    async def cancelled():
        work = asyncio.create_task(runtime._start_coding_task(run, {"task": "Fix", "repository": repo.name}))
        await asyncio.sleep(0.05)
        work.cancel()
        await asyncio.sleep(0.05)
        work.cancel()  # Stopped, and then out of time.
        with pytest.raises(asyncio.CancelledError):
            await work
        assert [task["status"] for task in workspaces.tasks()] == ["discarded"]
    asyncio.run(cancelled())


def test_a_stop_is_saved_before_the_run_ends(tmp_path):
    store = Store(tmp_path / "s.sqlite")

    class Slow(ScriptedProvider):
        async def complete(self, messages, tools=None):
            await asyncio.sleep(30)

    async def stop():
        runtime = Runtime(store, Toolbox(tmp_path), Slow(None), auto_memory=False)
        run = runtime.start(store.create_conversation()["id"], "Go")["id"]
        await asyncio.sleep(0.05)
        assert runtime.cancel(run)
        with store._connection() as conn:
            assert conn.execute("SELECT 1 FROM run_cancellations WHERE run_id=?", (run,)).fetchone()
        await asyncio.gather(runtime.tasks[run], return_exceptions=True)
        await runtime.close()
        return store.get_run(run)["status"]
    assert asyncio.run(stop()) == "cancelled"


# The command line and the monitor

def watching(monkeypatch, streams, statuses):
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    asked, statuses = [], iter(statuses)

    def answer(request):
        if request.url.path.endswith("/events"):
            asked.append(request.url.params["after"])
            body = streams.pop(0) if streams else ""
            if body is None:
                raise httpx.ReadError("gone")
            return httpx.Response(200, text=body)
        return httpx.Response(200, json={"run": {"id": "r", "status": next(statuses)}})
    client = cli.Client("http://127.0.0.1:1")
    client.http = httpx.Client(base_url="http://127.0.0.1:1/api/", transport=httpx.MockTransport(answer))
    return client, asked


def test_watch_goes_on_after_a_lost_connection(monkeypatch, capsys):
    event = 'id: {0}\ndata: {{"id": {0}, "kind": "x", "data": {{}}}}\n\n'
    client, asked = watching(monkeypatch, [event.format(4), None, event.format(9)], ["running", "completed", "completed"])
    assert client.watch("r")["status"] == "completed" and asked == ["0", "4", "4", "9"]
    assert capsys.readouterr().out.count('"kind"') == 2


def test_watch_does_not_call_a_running_run_ended(monkeypatch):
    client, _ = watching(monkeypatch, [], ["running"] * 50)
    with pytest.raises(ValueError, match="may still be going"):
        client.watch("r")


@pytest.mark.parametrize("broken, error", ((FakeResponse({}, status=429), "HTTP 429"), (FakeResponse(["no message"]), "1 message(s) could not be read")))
def test_mail_read_before_an_error_is_kept(tmp_path, broken, error):
    store = Store(tmp_path / "monitor.sqlite")
    Ledger(store)
    _profile(store, "reader", ["gmail"])
    url = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
    routes = {"https://oauth2.googleapis.com/token": FakeResponse({"access_token": "t"}),
              url: FakeResponse({"messages": [{"id": "1"}, {"id": "2"}]}),
              f"{url}/1": FakeResponse({"payload": {"headers": [{"name": "Subject", "value": "Hello"}]}}),
              f"{url}/2": broken}
    monitor = AgentMonitor(store, environ={"HORIZON_GMAIL_CLIENT_ID": "i", "HORIZON_GMAIL_CLIENT_SECRET": "s",
                                           "HORIZON_GMAIL_REFRESH_TOKEN": "r"},
                           client_factory=lambda **_: FakeClient(routes, []))
    asyncio.run(monitor.scan_once())
    with store._connection() as conn:
        assert [row["item_id"] for row in conn.execute("SELECT item_id FROM agent_monitor_cache")] == ["1"]
        assert error in conn.execute("SELECT error FROM agent_monitor_sources").fetchone()["error"]


def test_large_results_keep_more_than_before():
    kept = _truncate_result({"stdout": "x" * 3_000})
    assert kept["stdout"] == "x" * 3_000 and MAX_TOOL_OUTPUT_CHARS >= 3_800
